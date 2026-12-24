export const API_BASE_URL = 'http://localhost:8000'

export const DEFAULT_MODEL = 'gemini-3.5-flash-lite'

// The backend only talks to Gemini, so list only Gemini models here
export const MODEL_CHOICES = [
    { id: 'gemini-3.5-flash-lite', name: 'Gemini 3.5 Flash-Lite', icon: '⚡' },
    { id: 'gemini-3.8-flash', name: 'Gemini 3.8 Flash', icon: '✨' }
]
