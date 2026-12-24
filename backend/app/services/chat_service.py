import logging
import time
from pathlib import Path

from sqlalchemy.orm import Session
from sqlalchemy.sql import func
from fastapi import HTTPException

from app.core.config import settings
from app.core.uploads import UPLOAD_DIR, detect_image_type
from app.models.agent import Agent
from app.models.conversation import Conversation
from app.models.message import Message
from app.schemas import ConversationCreate
from app.services.agent_service import get_agent_by_id
from app.services.ai.gemini_service import get_gemini_response, stream_gemini_response
from app.services.ai.vision_service import build_image_message, get_gemini_vision_response
from app.services.rag.retrieval_service import retrieve_document_context

logger = logging.getLogger(__name__)

# Shown in the chat when an image is sent without any text
IMAGE_ONLY_TEXT = "📷 Image uploaded for analysis."


# ── Conversation CRUD ─────────────────────────────────────────────────────────

def create_conversation(db: Session, data: ConversationCreate, user_id: int | None = None) -> Conversation:
    agent = get_agent_by_id(db, data.agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent {data.agent_id} not found.")
        
    # Security: Ensure the user can only use public agents or their own agents
    if not agent.is_public and agent.user_id != user_id:
        raise HTTPException(status_code=403, detail="You do not have permission to use this agent.")
        
    conv = Conversation(title=data.title, agent_id=data.agent_id, user_id=user_id)
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def get_conversation(db: Session, conv_id: int, user_id: int | None = None) -> Conversation:
    q = db.query(Conversation).filter(Conversation.id == conv_id)
    if user_id is not None:
        q = q.filter(Conversation.user_id == user_id)
    conv = q.first()
    if not conv:
        raise HTTPException(status_code=404, detail=f"Conversation {conv_id} not found.")
    return conv


def list_conversations(db: Session, user_id: int | None = None) -> list[Conversation]:
    q = db.query(Conversation)
    if user_id is not None:
        q = q.filter(Conversation.user_id == user_id)
    return q.order_by(Conversation.updated_at.desc()).all()


def delete_conversation(db: Session, conv_id: int, user_id: int | None = None) -> None:
    conv = get_conversation(db, conv_id, user_id=user_id)
    db.delete(conv)
    db.commit()


# ── Prompt building ───────────────────────────────────────────────────────────

def build_instruction(conv: Conversation, agent: Agent, query: str = "", document_user_id: int | None = None) -> str:
    """Combine the agent's instructions, the user's global prompt and, if requested, document context."""
    instruction = agent.instruction_template
    if conv.user and conv.user.system_prompt:
        instruction += f"\n\n[USER GLOBAL INSTRUCTIONS]:\n{conv.user.system_prompt}"

    if document_user_id is not None:
        doc_context = retrieve_document_context(query, document_user_id)
        if doc_context:
            instruction += f"\n\n[DOCUMENT CONTEXT]:\nYou are a document-aware assistant. Use ONLY the provided context below to answer accurately. If the answer is not in the context, say you don't know based on the documents.\n{doc_context}"
    return instruction


# ── Message CRUD ──────────────────────────────────────────────────────────────

def get_messages(db: Session, conv_id: int) -> list[Message]:
    get_conversation(db, conv_id)  # validates existence
    return (
        db.query(Message)
        .filter(Message.conversation_id == conv_id)
        .order_by(Message.created_at.asc())
        .all()
    )


def send_message(db: Session, conv_id: int, user_content: str, use_documents: bool = False, user_id: int | None = None, model_name: str | None = None):
    """
    Persist the user message, call Gemini with full history, persist assistant reply.
    Returns (user_msg, assistant_msg).
    """
    conv = get_conversation(db, conv_id)
    agent = get_agent_by_id(db, conv.agent_id)

    # Load existing history for Gemini context
    past_messages = get_messages(db, conv_id)
    history = [
        {"role": msg.role, "parts": [msg.content]}
        for msg in past_messages
    ]

    # Persist user message
    user_msg = Message(
        conversation_id=conv_id, 
        role="user", 
        content=user_content,
        used_rag=use_documents,
        agent_id=agent.id
    )
    db.add(user_msg)
    
    # Auto-title conversation if this is the first message
    if not past_messages:
        # Truncate to 50 chars
        new_title = user_content[:50].strip()
        if len(user_content) > 50:
            new_title += "…"
        conv.title = new_title
        db.add(conv)

    db.commit()
    db.refresh(user_msg)
    
    final_instruction = build_instruction(
        conv, agent, user_content, document_user_id=user_id if use_documents else None
    )

    # Call Gemini
    start_time = time.time()
    try:
        reply_text, token_usage = get_gemini_response(
            instruction=final_instruction,
            history=history,
            user_message=user_content,
            model_name=model_name,
        )
    except Exception as e:
        discard_message(db, user_msg.id)
        raise HTTPException(status_code=502, detail=f"Gemini API error: {str(e)}")
    response_time_ms = int((time.time() - start_time) * 1000)

    # Persist assistant reply
    assistant_msg = Message(
        conversation_id=conv_id, 
        role="model", 
        content=reply_text,
        prompt_tokens=token_usage.get("prompt_tokens", 0),
        completion_tokens=token_usage.get("completion_tokens", 0),
        total_tokens=token_usage.get("total_tokens", 0),
        response_time_ms=response_time_ms,
        used_rag=use_documents,
        model_name=model_name or settings.gemini_model,
        agent_id=agent.id
    )
    db.add(assistant_msg)
    
    conv.total_tokens += token_usage.get("total_tokens", 0)
    db.add(conv)
    
    db.commit()
    db.refresh(assistant_msg)

    # Update conversation updated_at via touch
    db.query(Conversation).filter(Conversation.id == conv_id).update(
        {"updated_at": user_msg.created_at}
    )
    db.commit()

    return user_msg, assistant_msg


def update_conversation(db: Session, conv_id: int, title: str, user_id: int | None = None) -> Conversation:
    conv = get_conversation(db, conv_id, user_id)
    conv.title = title
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def discard_message(db: Session, msg_id: int) -> None:
    """Remove a question that got no reply, so that sending it again doesn't save it twice."""
    try:
        db.query(Message).filter(Message.id == msg_id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not discard unanswered message %s", msg_id)


def rebuild_gemini_message(user_msg: Message) -> str | list:
    """Return what was originally sent to Gemini for a saved user message, including its image."""
    if not user_msg.image_url:
        return user_msg.content
    try:
        image_bytes = (UPLOAD_DIR / Path(user_msg.image_url).name).read_bytes()
    except FileNotFoundError:
        raise HTTPException(status_code=400, detail="The image for this message is no longer available.")
    mime_type = detect_image_type(image_bytes)
    if mime_type is None:
        raise HTTPException(status_code=400, detail="The image for this message can't be read.")
    text = "" if user_msg.content == IMAGE_ONLY_TEXT else user_msg.content
    return build_image_message(text, image_bytes, mime_type)


def prepare_regenerate(db: Session, conv_id: int, use_documents: bool = False, user_id: int | None = None):
    """
    Like prepare_stream_message, but answers the latest user message again.
    The old reply is kept until the caller has a new one to save (see delete_replies_to).
    """
    conv = get_conversation(db, conv_id)
    agent = get_agent_by_id(db, conv.agent_id)

    messages = sorted(get_messages(db, conv_id), key=lambda m: m.id)
    user_msg = next((m for m in reversed(messages) if m.role == "user"), None)
    if user_msg is None:
        raise HTTPException(status_code=400, detail="There is no message to regenerate a reply for.")

    history = [{"role": m.role, "parts": [m.content]} for m in messages if m.id < user_msg.id]
    instruction = build_instruction(
        conv, agent, user_msg.content, document_user_id=user_id if use_documents else None
    )
    return user_msg, instruction, history


def delete_replies_to(db: Session, conv_id: int, user_msg_id: int, before_id: int) -> None:
    """Delete replies to a user message that are older than before_id. Does not commit."""
    db.query(Message).filter(
        Message.conversation_id == conv_id,
        Message.role == "model",
        Message.id > user_msg_id,
        Message.id < before_id,
    ).delete(synchronize_session=False)


def prepare_stream_message(db: Session, conv_id: int, user_content: str, use_documents: bool = False, user_id: int | None = None):
    """
    Persists the user message and returns everything needed to start a Gemini stream:
    Returns (user_msg, agent_instruction, history).
    The caller is responsible for streaming + saving the assistant reply.
    """
    conv = get_conversation(db, conv_id)
    agent = get_agent_by_id(db, conv.agent_id)

    # Build Gemini chat history from past messages
    past_messages = get_messages(db, conv_id)
    history = [
        {"role": msg.role, "parts": [msg.content]}
        for msg in past_messages
    ]

    # Auto-title if this is the first message in the conversation
    if not past_messages:
        new_title = user_content[:50].strip()
        if len(user_content) > 50:
            new_title += "…"
        conv.title = new_title
        db.add(conv)

    # Persist user message now (before streaming starts)
    user_msg = Message(
        conversation_id=conv_id,
        role="user",
        content=user_content,
        used_rag=use_documents,
        agent_id=agent.id
    )
    db.add(user_msg)
    db.commit()
    db.refresh(user_msg)
    
    final_instruction = build_instruction(
        conv, agent, user_content, document_user_id=user_id if use_documents else None
    )

    return user_msg, final_instruction, history


def send_message_with_image(
    db: Session,
    conv_id: int,
    user_content: str,
    image_bytes: bytes,
    mime_type: str,
    file_url: str,
    model_name: str | None = None,
):
    """
    Persist user message with image reference, call Gemini vision API,
    persist assistant reply. Returns (user_msg, assistant_msg).
    """
    conv = get_conversation(db, conv_id)
    agent = get_agent_by_id(db, conv.agent_id)

    # Load existing history (text only for Gemini chat context)
    past_messages = get_messages(db, conv_id)
    history = [
        {"role": msg.role, "parts": [msg.content]}
        for msg in past_messages
    ]

    # Display text for the user message bubble
    display_text = user_content or IMAGE_ONLY_TEXT

    # Auto-title if first message
    if not past_messages:
        new_title = (user_content or "Image analysis")[:50].strip()
        if len(user_content) > 50:
            new_title += "…"
        conv.title = new_title
        db.add(conv)

    # Persist user message with image reference
    user_msg = Message(
        conversation_id=conv_id,
        role="user",
        content=display_text,
        image_url=file_url,
        used_rag=False,
        agent_id=agent.id
    )
    db.add(user_msg)
    db.commit()
    db.refresh(user_msg)

    # Call Gemini vision API
    start_time = time.time()
    try:
        reply_text, token_usage = get_gemini_vision_response(
            instruction=build_instruction(conv, agent),
            history=history,
            user_message=user_content,
            image_bytes=image_bytes,
            mime_type=mime_type,
            model_name=model_name,
        )
    except Exception as e:
        discard_message(db, user_msg.id)
        raise HTTPException(status_code=502, detail=f"Gemini vision API error: {str(e)}")
    response_time_ms = int((time.time() - start_time) * 1000)

    # Persist assistant reply
    assistant_msg = Message(
        conversation_id=conv_id, 
        role="model", 
        content=reply_text,
        prompt_tokens=token_usage.get("prompt_tokens", 0),
        completion_tokens=token_usage.get("completion_tokens", 0),
        total_tokens=token_usage.get("total_tokens", 0),
        response_time_ms=response_time_ms,
        used_rag=False,
        model_name=model_name or settings.gemini_model,
        agent_id=agent.id
    )
    db.add(assistant_msg)
    
    conv.total_tokens += token_usage.get("total_tokens", 0)
    db.add(conv)
    
    db.commit()
    db.refresh(assistant_msg)

    # Touch conversation updated_at
    db.query(Conversation).filter(Conversation.id == conv_id).update(
        {"updated_at": user_msg.created_at}
    )
    db.commit()

    return user_msg, assistant_msg
