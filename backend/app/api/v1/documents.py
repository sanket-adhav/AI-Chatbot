import logging
import os
import uuid
from typing import List

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, BackgroundTasks
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.uploads import DOCUMENT_DIR
from app.models.document import Document
from app.models.user import User
from app.schemas import DocumentResponse
from app.core.security import get_current_user
from app.workers.document_processor import process_document_background
from app.services.rag.vector_store import delete_by_document_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])


@router.get("", response_model=List[DocumentResponse])
def get_documents(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve all documents uploaded by the current user."""
    docs = db.query(Document).filter(Document.user_id == current_user.id).order_by(Document.created_at.desc()).all()
    return docs


@router.post("/upload", response_model=DocumentResponse)
def upload_document(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Upload a new PDF document, start processing in background."""
    max_bytes = settings.max_document_size_mb * 1024 * 1024
    content = file.file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=f"PDF too large. Max {settings.max_document_size_mb} MB.")
    if not file.filename.lower().endswith('.pdf') or not content.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    # The client's filename is stored for display only, never used as a path
    file_path = str(DOCUMENT_DIR / f"{current_user.id}_{uuid.uuid4().hex}.pdf")

    try:
        with open(file_path, "wb") as buffer:
            buffer.write(content)
    except OSError:
        logger.exception("Could not save uploaded document")
        raise HTTPException(status_code=500, detail="Could not save file.")
        
    # Create DB entry
    db_doc = Document(
        user_id=current_user.id,
        filename=file.filename,
        file_path=file_path,
        status="processing"
    )
    db.add(db_doc)
    db.commit()
    db.refresh(db_doc)
    
    # Trigger background processing
    background_tasks.add_task(process_document_background, db, db_doc.id)
    
    return db_doc


@router.delete("/{document_id}")
def delete_document(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a document, its physical file, and its vector embeddings."""
    doc = db.query(Document).filter(Document.id == document_id, Document.user_id == current_user.id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
        
    # 1. Delete from vector store
    delete_by_document_id(doc.id)
    
    # 2. Delete physical file
    if os.path.exists(doc.file_path):
        try:
            os.remove(doc.file_path)
        except Exception as e:
            # Log error but don't fail deletion
            pass
            
    # 3. Delete from DB
    db.delete(doc)
    db.commit()
    
    return {"message": "Document deleted successfully"}
