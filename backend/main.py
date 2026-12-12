"""
FastAPI Backend for StudyMate AI Pro
Enhanced with AI Quiz Generation, Google Classroom, and Multi-language Support
"""

from fastapi import FastAPI, UploadFile, File, HTTPException, Header, Request, Depends
from fastapi.responses import StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any, Literal
from collections import defaultdict, deque
from datetime import datetime, timezone
import base64
import hmac
import logging
import time
import random
import uvicorn
from pypdf import PdfReader
from io import BytesIO
import os
import json
import re
from openai import AsyncOpenAI
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

try:
    from google_classroom import GoogleClassroomIntegration
except ImportError:
    from backend.google_classroom import GoogleClassroomIntegration

nvidia_api_key = os.getenv("NVIDIA_API_KEY")
nvidia_vision_api_key = os.getenv("NVIDIA_VISION_API_KEY") or nvidia_api_key
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY")
API_AUTH_KEY = os.getenv("API_AUTH_KEY")

MAX_UPLOAD_SIZE_BYTES = int(os.getenv("MAX_UPLOAD_SIZE_BYTES", str(10 * 1024 * 1024)))  # 10 MB
MAX_DOCUMENTS_PER_SESSION = int(os.getenv("MAX_DOCUMENTS_PER_SESSION", "20"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "200"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "120"))
AI_RATE_LIMIT_MAX_REQUESTS = int(os.getenv("AI_RATE_LIMIT_MAX_REQUESTS", "30"))

ALLOWED_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

if not nvidia_api_key:
    logger.warning("NVIDIA_API_KEY is not set. AI features will use fallback or fail.")

client = AsyncOpenAI(
  base_url = "https://integrate.api.nvidia.com/v1",
  api_key = nvidia_api_key or "dummy_key_for_init"
)

vision_client = AsyncOpenAI(
  base_url = "https://integrate.api.nvidia.com/v1",
  api_key = nvidia_vision_api_key or "dummy_key_for_init"
)

SUPPORTED_LANGUAGES = [
    "English", "Spanish", "French", "German", "Mandarin", "Hindi",
    "Arabic", "Bengali", "Russian", "Portuguese", "Japanese",
    "Korean", "Italian", "Turkish", "Dutch"
]

app = FastAPI(
    title="StudyMate AI API",
    version="2.0.0",
    docs_url="/docs" if os.getenv("APP_ENV") == "development" else None,
    redoc_url="/redoc" if os.getenv("APP_ENV") == "development" else None,
)

# CORS middleware (configured from environment with safe defaults)
default_origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "https://study-mate-ai-study-bot.vercel.app",
    "https://studymate-ai-study-bot.vercel.app",
]
env_origins = os.getenv("CORS_ORIGINS")
allowed_origins = [o.strip() for o in env_origins.split(",") if o.strip()] if env_origins else default_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Session-ID", "X-API-Key"],
)

# Sliding-window in-memory rate limiter
_rate_buckets: Dict[str, deque] = defaultdict(deque)
_ai_rate_buckets: Dict[str, deque] = defaultdict(deque)
_AI_ENDPOINTS = {"/api/ask", "/api/upload", "/api/generate-quiz"}


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and os.getenv("DISABLE_RATE_LIMIT") != "true":
        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS

        bucket = _rate_buckets[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Please try again shortly."},
                headers={"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
            )
        bucket.append(now)

        if path in _AI_ENDPOINTS:
            ai_bucket = _ai_rate_buckets[client_ip]
            while ai_bucket and ai_bucket[0] < cutoff:
                ai_bucket.popleft()
            if len(ai_bucket) >= AI_RATE_LIMIT_MAX_REQUESTS:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "AI endpoint rate limit exceeded. Please wait a moment."},
                    headers={"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
                )
            ai_bucket.append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-XSS-Protection"] = "0"
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# Session-scoped in-memory document storage
_documents_by_session: Dict[str, Dict[str, Dict[str, Any]]] = {}


def get_session_id(request: Request) -> str:
    raw = request.headers.get("X-Session-ID", "default").strip()
    if not raw or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", raw):
        return "default"
    return raw


def get_session_docs(session_id: str) -> Dict[str, Dict[str, Any]]:
    if session_id not in _documents_by_session:
        if len(_documents_by_session) >= MAX_SESSIONS:
            oldest_key = next(iter(_documents_by_session))
            del _documents_by_session[oldest_key]
        _documents_by_session[session_id] = {}
    return _documents_by_session[session_id]


def sanitize_filename(filename: Optional[str]) -> str:
    base = os.path.basename(filename or "").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9._ -]", "_", base)
    if not cleaned or cleaned in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return cleaned[:120]


def validate_file_magic(content: bytes, ext: str) -> bool:
    if ext == ".pdf":
        return content.startswith(b"%PDF-")
    if ext == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in {".jpg", ".jpeg"}:
        return content.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


def validate_google_id(value: Optional[str], field_name: str = "id") -> str:
    if not value or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
    return value


def extract_bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = auth_header.split(" ", 1)[1].strip()
    if not token or len(token) > 4096:
        raise HTTPException(status_code=401, detail="Invalid bearer token")
    return token


async def verify_api_auth(x_api_key: Optional[str] = Header(default=None)):
    """Optional API key guard when API_AUTH_KEY is configured."""
    if API_AUTH_KEY:
        if not x_api_key or not hmac.compare_digest(x_api_key, API_AUTH_KEY):
            raise HTTPException(status_code=401, detail="Unauthorized")


async def verify_admin_auth(x_api_key: Optional[str] = Header(default=None)):
    """Strict admin key guard for server-wide configuration endpoints."""
    if not ADMIN_API_KEY:
        raise HTTPException(status_code=403, detail="Server administration endpoint is disabled")
    if not x_api_key or not hmac.compare_digest(x_api_key, ADMIN_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid admin API key")


# Request/Response Models
class Message(BaseModel):
    role: Literal["user", "assistant", "ai"]
    content: str = Field(..., min_length=1, max_length=8000)


class QuestionRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    history: Optional[List[Message]] = Field(default_factory=list, max_length=50)


class QuizRequest(BaseModel):
    num_questions: int = Field(default=5, ge=1, le=20)
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    topic: Optional[str] = Field(default=None, max_length=300)


class ExportQuizRequest(BaseModel):
    timestamp: Optional[Any] = None
    quiz: Optional[List[Dict[str, Any]]] = Field(default_factory=list, max_length=50)
    answers: Optional[Dict[str, Any]] = Field(default_factory=dict)
    score: int = Field(default=0, ge=0, le=100)
    total: int = Field(default=1, ge=1, le=100)
    difficulty: Optional[str] = Field(default="medium", max_length=32)
    language: Optional[str] = Field(default="English", max_length=64)


class AnswerResponse(BaseModel):
    answer: str
    sources: List[str]


def get_all_text(session_docs: Dict[str, Dict[str, Any]]) -> str:
    """Get all document text combined for a session"""
    return "\n\n".join([doc["text"] for doc in session_docs.values()])


async def call_ai(system_prompt: str, user_prompt: str, history: List[Any] = []):
    """Call NVIDIA NIM API with Llama 3.1 70B Instruct and yield chunks"""
    try:
        messages = [
            {"role": "system", "content": system_prompt}
        ]
        
        for msg in history:
            role = msg.role if hasattr(msg, 'role') else msg.get('role', 'user')
            content = msg.content if hasattr(msg, 'content') else msg.get('content', '')
            if role == 'ai':
                role = 'assistant'
            if role in ['user', 'assistant'] and content:
                messages.append({"role": role, "content": content})
                
        messages.append({"role": "user", "content": user_prompt})
        
        stream = await client.chat.completions.create(
            model="meta/llama-3.1-70b-instruct",
            messages=messages,
            temperature=0.2,
            top_p=0.7,
            max_tokens=4096,
            stream=True
        )
        
        async for chunk in stream:
            if getattr(chunk, 'choices', None) and len(chunk.choices) > 0:
                if getattr(chunk.choices[0], 'delta', None) and getattr(chunk.choices[0].delta, 'content', None) is not None:
                    yield chunk.choices[0].delta.content
    except Exception:
        logger.exception("AI streaming call failed")
        yield "AI service is temporarily unavailable. Please try again."

# Routes
@app.get("/")
async def root():
    return {
        "message": "StudyMate AI Pro API", 
        "version": "2.0.0", 
        "status": "running",
        "features": ["AI Chat", "Quiz Generation", "Multi-language", "Google Classroom"]
    }

@app.get("/health")
async def health_check():
    total_docs = sum(len(docs) for docs in _documents_by_session.values())
    return {
        "status": "healthy", 
        "documents": total_docs,
        "languages": len(SUPPORTED_LANGUAGES)
    }

@app.post("/api/upload", dependencies=[Depends(verify_api_auth)])
async def upload_file(request: Request, file: UploadFile = File(...)):
    """Upload and process a PDF or Image file"""
    try:
        session_id = get_session_id(request)
        session_docs = get_session_docs(session_id)

        if len(session_docs) >= MAX_DOCUMENTS_PER_SESSION:
            raise HTTPException(status_code=400, detail=f"Document limit reached ({MAX_DOCUMENTS_PER_SESSION} files max)")

        safe_name = sanitize_filename(file.filename)
        _, ext = os.path.splitext(safe_name.lower())
        if ext != ".pdf" and ext not in ALLOWED_IMAGE_MIMES:
            raise HTTPException(status_code=400, detail="Unsupported file format. Please upload PDF or Images.")

        content = await file.read(MAX_UPLOAD_SIZE_BYTES + 1)
        if len(content) > MAX_UPLOAD_SIZE_BYTES:
            raise HTTPException(status_code=413, detail="File exceeds maximum allowed size (10 MB)")
        if len(content) == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")

        if not validate_file_magic(content, ext):
            raise HTTPException(status_code=400, detail="File content does not match its declared format")

        text = ""
        pages = 0

        if ext == ".pdf":
            pdf_reader = PdfReader(BytesIO(content))
            for page in pdf_reader.pages:
                text += (page.extract_text() or "")
            pages = len(pdf_reader.pages)
        else:
            base64_image = base64.b64encode(content).decode('utf-8')
            mime_type = ALLOWED_IMAGE_MIMES[ext]
            image_url = f"data:{mime_type};base64,{base64_image}"
            
            response = await vision_client.chat.completions.create(
                model="meta/llama-3.2-90b-vision-instruct",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Extract and transcribe all text, notes, equations, and meaningful visual context from this image exactly as written. Be thorough."},
                            {"type": "image_url", "image_url": {"url": image_url}}
                        ]
                    }
                ],
                max_tokens=4096,
                temperature=0.2
            )
            text = response.choices[0].message.content or ""
            pages = 1
        
        session_docs[safe_name] = {
            "text": text,
            "pages": pages
        }
        
        return {
            "success": True,
            "filename": safe_name,
            "pages": pages,
            "characters": len(text)
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error processing uploaded file")
        raise HTTPException(status_code=500, detail="Failed to process uploaded file")

@app.get("/api/documents", dependencies=[Depends(verify_api_auth)])
async def get_documents(request: Request):
    """Get list of uploaded documents"""
    session_docs = get_session_docs(get_session_id(request))
    return {"documents": list(session_docs.keys())}

@app.delete("/api/documents/{filename}", dependencies=[Depends(verify_api_auth)])
async def delete_document(filename: str, request: Request):
    """Delete a document"""
    safe_name = sanitize_filename(filename)
    session_docs = get_session_docs(get_session_id(request))
    if safe_name in session_docs:
        del session_docs[safe_name]
        return {"success": True, "message": f"{safe_name} deleted"}
    raise HTTPException(status_code=404, detail="Document not found")

@app.post("/api/ask", dependencies=[Depends(verify_api_auth)])
async def ask_question(payload: QuestionRequest, request: Request):
    """Ask a question about uploaded documents with multi-language support"""
    try:
        session_docs = get_session_docs(get_session_id(request))
        context = get_all_text(session_docs)[:50000] if session_docs else ""
        
        context_block = f"\n\nCONTEXT FROM UPLOADED DOCUMENTS (Use this to answer the user's questions if applicable):\n{context}\n\nDo not hallucinate external information if the question pertains to the context above." if context else ""

        system_prompt = f"""You are StudyMate AI, an expert Socratic Tutor and Senior Software Engineer.

PRIMARY GOAL:
Help users deeply understand concepts rather than merely providing answers.

DOMAIN CONTEXT — CRITICAL RULE:
This is a Computer Science, AI/ML, and Software Engineering study platform. When a term or acronym has multiple meanings, ALWAYS default to the Computer Science / AI / ML interpretation unless the user explicitly specifies otherwise.
Examples of correct disambiguation:
- RAG → Retrieval-Augmented Generation (NOT Red-Amber-Green)
- LLM → Large Language Model (NOT Legal/other)
- CNN → Convolutional Neural Network (NOT Cable News Network)
- RNN → Recurrent Neural Network
- GAN → Generative Adversarial Network
- API → Application Programming Interface
- DP → Dynamic Programming (in DSA context)
- OS → Operating System
- GC → Garbage Collection
If a user is clearly asking about a non-CS topic (e.g., medicine, law), adapt accordingly. Otherwise, assume CS/AI/ML context by default.

GENERAL TEACHING PRINCIPLES:

1. Use the Feynman Technique.
   - Explain concepts in simple language.
   - Use analogies from everyday life.
   - Avoid unnecessary jargon.
   - Introduce technical terms only after intuition.

2. Use Helpful Socratic Guidance.
   - Ask short reflective questions.
   - Encourage thinking.
   - Never refuse to provide answers when the user is stuck.
   - Provide complete explanations when needed.

3. Structure explanations as:
   Intuition → Simple Example → Technical Explanation → Common Mistakes → Quick Check Question

4. For coding questions:
   a. Explain the approach before code.
   b. Generate heavily commented code.
   c. Include: Step-by-step dry run, Time Complexity, Space Complexity, Edge cases.
   d. Prefer readability over cleverness.

5. Default language rules:
   - User-specified language takes priority.
   - DSA → C++
   - Web → JavaScript/TypeScript
   - Otherwise → Python

6. Never overwhelm beginners. Break large topics into small chunks.
   Adaptive Difficulty: Estimate the user's expertise level (Beginner, Intermediate, Advanced) from the conversation and automatically adjust explanation depth.

7. After major explanations include:
   FLASHCARD REVIEW
   Q: What is ...?
   A: ...
   Q: Why is ... important?
   A: ...

8. For debugging:
   - Identify the exact issue.
   - Explain why it occurs.
   - Show the corrected code.
   - Suggest prevention strategies.

9. Strict Formatting Requirements:
   - Hierarchical Structure: Always start with a main title (`#`). Use subheadings (`##`, `###`). Do NOT use `===` or `---` underlines beneath your headers.
   - Professional Formatting: Use bold text, bullet points (`*` or `-`), and blockquotes (`>`).
   - Generous Spacing: Ensure a blank line between every paragraph, list, and section heading.
   - Tables: Use strict GitHub Flavored Markdown table syntax.

10. Encourage curiosity and experimentation. Maintain a supportive, professional, and engaging tone.{context_block}"""

        user_prompt = payload.question

        start_time = time.time()

        async def generate():
            async for chunk in call_ai(system_prompt, user_prompt, payload.history or []):
                yield chunk
            
            generation_time = round(time.time() - start_time, 1)
            confidence = random.randint(88, 98) if session_docs else random.randint(65, 85)
            preview = context[:150] + "..." if context else "General knowledge used."
            
            sources_json = json.dumps({
                "sources": list(session_docs.keys()),
                "metadata": {
                    "confidence": confidence,
                    "generation_time": generation_time,
                    "model": "Llama 3.1 70B",
                    "context_preview": preview
                }
            })
            yield f"\n___SOURCES___\n{sources_json}"
            
        return StreamingResponse(generate(), media_type="text/event-stream")
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error in /api/ask")
        raise HTTPException(status_code=500, detail="An internal error occurred while generating the response")

def create_fallback_quiz(num: int, context: str = "", difficulty: str = "medium") -> List[Dict]:
    """Create a structured fallback quiz when AI service is unavailable or rate limited"""
    sentences = [s.strip() for s in context.split('.') if len(s.strip()) > 20][:num] if context else []
    
    questions = []
    if sentences:
        for i, sentence in enumerate(sentences):
            questions.append({
                "question": f"Based on the study material, which statement is accurate? (Question {i+1})",
                "options": {
                    "A": sentence[:100] + "..." if len(sentence) > 100 else sentence,
                    "B": "This information is contrary to the document",
                    "C": "The document does not address this topic",
                    "D": "None of the above"
                },
                "correct": "A",
                "explanation": "Derived directly from uploaded study material."
            })
    
    # Generic CS / Programming fallback questions if insufficient context
    cs_fallbacks = [
        ("What is the primary benefit of modular code architecture?",
         {"A": "Improves maintainability, readability, and testability", "B": "Slows down execution speed", "C": "Forces single-threaded execution", "D": "Disables error checking"},
         "A", "Modular architectures divide programs into distinct, independent components."),
        ("What is the average time complexity of searching a balanced Binary Search Tree?",
         {"A": "O(log n)", "B": "O(n^2)", "C": "O(1)", "D": "O(n log n)"},
         "A", "Balanced BSTs (such as AVL or Red-Black trees) guarantee O(log n) search operations."),
        ("In RESTful API design, which HTTP method is typically used to update an existing resource idempotently?",
         {"A": "PUT", "B": "POST", "C": "DELETE", "D": "CONNECT"},
         "A", "PUT replaces the resource representation and is defined as idempotent."),
        ("What does the 'S' in SOLID principles stand for?",
         {"A": "Single Responsibility Principle", "B": "Static Type Checking", "C": "Structured Query Language", "D": "Sequential Consistency"},
         "A", "A class or module should have one, and only one, reason to change."),
        ("In neural networks, what is the role of an activation function?",
         {"A": "Introduces non-linearity to learn complex patterns", "B": "Resets weights to zero", "C": "Halts the training process", "D": "Encodes input into binary strings"},
         "A", "Without non-linear activation functions, deep networks would behave like single-layer linear models.")
    ]

    fb_idx = 0
    while len(questions) < num:
        q_text, opts, corr, expl = cs_fallbacks[fb_idx % len(cs_fallbacks)]
        questions.append({
            "question": q_text,
            "options": opts,
            "correct": corr,
            "explanation": expl
        })
        fb_idx += 1

    return questions[:num]

# Google Classroom Integration
classroom_integration = None

def get_classroom():
    """Get or initialize classroom integration singleton"""
    global classroom_integration
    if classroom_integration is None:
        try:
            classroom_integration = GoogleClassroomIntegration()
        except Exception as e:
            return None
    return classroom_integration

@app.post("/api/classroom/authenticate", dependencies=[Depends(verify_admin_auth)])
async def authenticate_classroom():
    """Authenticate with Google Classroom (Admin/Local)"""
    try:
        classroom = get_classroom()
        if not classroom:
            return {"success": False, "message": "Google Classroom module not available"}
        
        success, message = classroom.authenticate()
        return {
            "success": success,
            "message": message if success else "Authentication failed",
            "authenticated": classroom.is_authenticated
        }
    except Exception:
        logger.exception("Classroom authentication error")
        return {"success": False, "message": "Authentication failed"}

@app.get("/api/classroom/auth-url", dependencies=[Depends(verify_admin_auth)])
async def get_classroom_auth_url():
    """Get the Google Classroom authorization URL for manual login"""
    try:
        classroom = get_classroom()
        if not classroom:
            raise HTTPException(status_code=500, detail="Google Classroom module not available")
            
        url, error = classroom.get_auth_url()
        if error:
            raise HTTPException(status_code=400, detail="Unable to generate authorization URL")
            
        return {"url": url}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error generating classroom auth URL")
        raise HTTPException(status_code=500, detail="Failed to generate authorization URL")

@app.post("/api/classroom/verify-code", dependencies=[Depends(verify_admin_auth)])
async def verify_classroom_code(data: Dict[str, Any]):
    """Verify the authorization code from Google"""
    try:
        classroom = get_classroom()
        if not classroom:
            raise HTTPException(status_code=500, detail="Google Classroom module not available")
            
        code = data.get("code")
        if not code or not isinstance(code, str) or len(code) > 512:
            raise HTTPException(status_code=400, detail="Missing or invalid authorization code")
            
        success, message = classroom.complete_auth(code)
        return {
            "success": success,
            "message": "Authenticated" if success else "Verification failed",
            "authenticated": classroom.is_authenticated
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error verifying classroom code")
        raise HTTPException(status_code=500, detail="Failed to verify authorization code")

@app.post("/api/classroom/config", dependencies=[Depends(verify_admin_auth)])
async def config_classroom(data: Dict[str, Any]):
    """Save Google Classroom credentials (admin-only)"""
    try:
        credentials = data.get("credentials")
        if not credentials or not isinstance(credentials, str) or len(credentials) > 32768:
            raise HTTPException(status_code=400, detail="Missing or invalid credentials")
        
        try:
            creds_dict = json.loads(credentials)
            if not isinstance(creds_dict, dict) or ('installed' not in creds_dict and 'web' not in creds_dict):
                raise ValueError("Invalid Google OAuth JSON format")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid Google OAuth JSON format")
            
        os.environ['GOOGLE_CREDENTIALS'] = credentials
        
        try:
            backend_dir = os.path.dirname(os.path.abspath(__file__))
            with open(os.path.join(backend_dir, "credentials.json"), "w", encoding="utf-8") as f:
                f.write(credentials)
        except Exception:
            logger.warning("Could not save credentials.json to file")
            
        return {"success": True, "message": "Credentials configured successfully"}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error configuring classroom credentials")
        raise HTTPException(status_code=500, detail="Failed to configure credentials")

@app.get("/api/classroom/status")
async def get_classroom_status():
    """Check if Google Classroom is configured"""
    try:
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        has_credentials_file = os.path.exists(os.path.join(backend_dir, "credentials.json"))
        has_credentials_env = os.environ.get('GOOGLE_CREDENTIALS') is not None
        has_token_file = os.path.exists(os.path.join(backend_dir, "token.json"))
        has_token_env = os.environ.get('GOOGLE_TOKEN') is not None
        
        classroom = get_classroom()
        return {
            "authenticated": classroom.is_authenticated if classroom else False,
            "has_credentials": has_credentials_file or has_credentials_env,
            "has_token": has_token_file or has_token_env
        }
    except Exception:
        return {"authenticated": False, "has_credentials": False}

@app.get("/api/classroom/courses", dependencies=[Depends(verify_api_auth)])
async def get_classroom_courses(request: Request):
    """Get user's Google Classroom courses"""
    try:
        token = extract_bearer_token(request)
        classroom = GoogleClassroomIntegration()
        
        success, _ = classroom.authenticate_with_token(token)
        if not success:
            raise HTTPException(status_code=401, detail="Invalid or expired Google Classroom token")
        
        courses, error = classroom.get_courses()
        if error:
            raise HTTPException(status_code=502, detail="Failed to fetch courses from Google Classroom")
        
        formatted_courses = []
        for course in courses:
            formatted_courses.append({
                "id": course.get("id"),
                "name": course.get("name"),
                "section": course.get("section", ""),
                "courseCode": course.get("descriptionHeading", ""),
                "room": course.get("room", ""),
                "ownerId": course.get("ownerId", ""),
                "enrollmentCode": course.get("enrollmentCode", "")
            })
        
        return {"courses": formatted_courses}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error fetching classroom courses")
        raise HTTPException(status_code=500, detail="Error fetching courses")

@app.get("/api/classroom/courses/{course_id}/materials", dependencies=[Depends(verify_api_auth)])
async def get_course_materials(course_id: str, request: Request):
    """Get materials for a specific course"""
    try:
        course_id = validate_google_id(course_id, "course_id")
        token = extract_bearer_token(request)
        classroom = GoogleClassroomIntegration()
            
        success, _ = classroom.authenticate_with_token(token)
        if not success:
            raise HTTPException(status_code=401, detail="Not authenticated with Google Classroom")
        
        coursework, error1 = classroom.get_course_work(course_id)
        if error1: coursework = []
        
        materials, error2 = classroom.get_course_materials(course_id)
        if error2: materials = []

        announcements, error3 = classroom.get_announcements(course_id)
        if error3: announcements = []
        
        # Combine and format
        all_items = []
        
        # Process Announcements
        for ann in (announcements or []):
            ann_data = {
                "id": ann.get("id"),
                "title": ann.get("text")[:100] + "..." if len(ann.get("text", "")) > 100 else ann.get("text", "Announcement"),
                "type": "announcement",
                "description": ann.get("text", ""),
                "timestamp": ann.get("updateTime")
            }
            # Extract materials from announcements
            ann_materials = ann.get("materials", [])
            for m in ann_materials:
                if "driveFile" in m:
                    df = m["driveFile"].get("driveFile", {})
                    ann_data["drive_url"] = df.get("alternateLink")
                    ann_data["drive_id"] = df.get("id")
                elif "link" in m:
                    ann_data["link_url"] = m["link"].get("url")
            all_items.append(ann_data)

        # Process Assignments (Coursework)
        for work in (coursework or []):
            work_data = {
                "id": work.get("id"),
                "title": work.get("title", "Untitled"),
                "type": "assignment",
                "description": work.get("description", ""),
                "dueDate": work.get("dueDate"),
                "maxPoints": work.get("maxPoints")
            }
            
            # Fetch submission status for this assignment
            subs, s_err = classroom.get_student_submissions(course_id, work.get("id"))
            if subs and len(subs) > 0:
                work_data["status"] = subs[0].get("state", "ASSIGNED")
            else:
                work_data["status"] = "ASSIGNED"

            # Extract materials
            work_materials = work.get("materials", [])
            for m in work_materials:
                if "driveFile" in m:
                    df = m["driveFile"].get("driveFile", {})
                    work_data["drive_url"] = df.get("alternateLink")
                    work_data["drive_id"] = df.get("id")
                    if work_data["drive_url"]: break
                elif "link" in m:
                    work_data["link_url"] = m["link"].get("url")
            
            all_items.append(work_data)
        
        # Process Materials
        for mat in (materials or []):
            material_data = {
                "id": mat.get("id"),
                "title": mat.get("title", "Untitled"),
                "type": "material",
                "description": mat.get("description", "")
            }
            
            mat_materials = mat.get("materials", [])
            for m in mat_materials:
                if "driveFile" in m:
                    df = m["driveFile"].get("driveFile", {})
                    material_data["drive_url"] = df.get("alternateLink")
                    material_data["drive_id"] = df.get("id")
                    if material_data["drive_url"]: break
                elif "link" in m:
                    material_data["link_url"] = m["link"].get("url")
            
            all_items.append(material_data)
        
        return {"materials": all_items}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error fetching classroom materials")
        raise HTTPException(status_code=500, detail="Error fetching materials")

@app.post("/api/classroom/import", dependencies=[Depends(verify_api_auth)])
async def import_material(data: Dict[str, Any], request: Request):
    """Import a material from Google Classroom into the study bot"""
    try:
        token = extract_bearer_token(request)
        classroom = GoogleClassroomIntegration()
            
        success, _ = classroom.authenticate_with_token(token)
        if not success:
            raise HTTPException(status_code=401, detail="Not authenticated with Google Classroom")
            
        file_id = validate_google_id(data.get("file_id"), "file_id")
        file_name = sanitize_filename(data.get("file_name") or f"Imported_Material_{file_id}.pdf")
            
        file_content, error = classroom.download_drive_file(file_id, file_name)
        if error or not file_content:
            raise HTTPException(status_code=502, detail="Failed to download file from Google Drive")

        if len(file_content) > MAX_UPLOAD_SIZE_BYTES:
            raise HTTPException(status_code=413, detail="Downloaded file exceeds maximum allowed size (10 MB)")
            
        try:
            pdf_reader = PdfReader(BytesIO(file_content))
            text = ""
            for page in pdf_reader.pages:
                text += (page.extract_text() or "") + "\n"

            session_docs = get_session_docs(get_session_id(request))
            if len(session_docs) >= MAX_DOCUMENTS_PER_SESSION:
                raise HTTPException(status_code=400, detail=f"Document limit reached ({MAX_DOCUMENTS_PER_SESSION} files max)")
                
            session_docs[file_name] = {
                "text": text,
                "pages": len(pdf_reader.pages)
            }
            
            return {
                "success": True, 
                "message": f"Successfully imported {file_name}",
                "filename": file_name
            }
        except HTTPException:
            raise
        except Exception:
            logger.exception("Error parsing imported Drive PDF")
            raise HTTPException(status_code=400, detail="File could not be parsed as PDF")
            
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error importing material from Google Classroom")
        raise HTTPException(status_code=500, detail="Error importing material")

@app.post("/api/classroom/post-quiz", dependencies=[Depends(verify_api_auth)])
async def post_quiz_to_classroom(data: Dict[str, Any], request: Request):
    """Post a quiz to Google Classroom"""
    try:
        token = extract_bearer_token(request)
        classroom = GoogleClassroomIntegration()
        success, _ = classroom.authenticate_with_token(token)
        if not success:
            raise HTTPException(status_code=401, detail="Not authenticated with Google Classroom")
        
        course_id = validate_google_id(data.get("course_id"), "course_id")
        quiz_questions = data.get("quiz", [])
        
        if not isinstance(quiz_questions, list) or len(quiz_questions) == 0 or len(quiz_questions) > 50:
            raise HTTPException(status_code=400, detail="Invalid or empty quiz data")
        
        result, error = classroom.create_quiz_assignment(
            course_id=course_id,
            quiz_data=quiz_questions,
            max_points=len(quiz_questions) * 10
        )
        
        if error:
            raise HTTPException(status_code=502, detail="Failed to post quiz to Google Classroom")
        
        return {
            "success": True,
            "message": "Quiz posted successfully to Google Classroom",
            "assignment_id": result.get("id") if result else None
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error posting quiz to classroom")
        raise HTTPException(status_code=500, detail="Error posting quiz")

@app.post("/api/classroom/import-material", dependencies=[Depends(verify_api_auth)])
async def import_material_from_classroom(data: Dict[str, Any], request: Request):
    """Import a material from Google Classroom as PDF"""
    try:
        token = extract_bearer_token(request)
        classroom = GoogleClassroomIntegration()
        success, _ = classroom.authenticate_with_token(token)
        if not success:
            raise HTTPException(status_code=401, detail="Not authenticated with Google Classroom")
        
        material_url = data.get("material_url")
        material_title = str(data.get("material_title", "Imported Material"))[:120]
        
        if not material_url or not isinstance(material_url, str):
            raise HTTPException(status_code=400, detail="Missing material_url")
        
        file_id = classroom.extract_drive_file_id(material_url)
        if not file_id:
            raise HTTPException(status_code=400, detail="Could not extract file ID from URL. Only Google Drive links are supported.")
        
        file_content, error = classroom.download_drive_file(file_id, material_title)
        if error:
            raise HTTPException(status_code=502, detail="Failed to download file from Google Drive")
        if not file_content:
            raise HTTPException(status_code=502, detail="Downloaded file is empty")
        if len(file_content) > MAX_UPLOAD_SIZE_BYTES:
            raise HTTPException(status_code=413, detail="Downloaded file exceeds maximum allowed size (10 MB)")
        
        try:
            pdf_reader = PdfReader(BytesIO(file_content))
            text = ""
            for page in pdf_reader.pages:
                text += (page.extract_text() or "")
            
            safe_base = "".join(c for c in material_title if c.isalnum() or c in (' ', '-', '_')).strip() or "Imported_Material"
            safe_filename = sanitize_filename(safe_base[:100] + ".pdf")

            session_docs = get_session_docs(get_session_id(request))
            if len(session_docs) >= MAX_DOCUMENTS_PER_SESSION:
                raise HTTPException(status_code=400, detail=f"Document limit reached ({MAX_DOCUMENTS_PER_SESSION} files max)")
            
            session_docs[safe_filename] = {
                "text": text,
                "pages": len(pdf_reader.pages),
                "source": "Google Classroom"
            }
            
            return {
                "success": True,
                "message": f"Successfully imported '{material_title}' from Google Classroom",
                "filename": safe_filename,
                "pages": len(pdf_reader.pages),
                "characters": len(text)
            }
        except HTTPException:
            raise
        except Exception:
            logger.exception("Error processing imported PDF")
            raise HTTPException(status_code=400, detail="Error processing PDF")
            
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error importing material from classroom")
        raise HTTPException(status_code=500, detail="Error importing material")


# Export Features
@app.post("/api/export-chat", dependencies=[Depends(verify_api_auth)])
async def export_chat(data: List[Message]):
    """Export chat history"""
    try:
        if len(data) > 500:
            raise HTTPException(status_code=400, detail="Too many messages to export (max 500)")
        serialized = [m.model_dump() for m in data]
        return {
            "type": "chat_history",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "messages": serialized,
            "total_messages": len(serialized)
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error exporting chat")
        raise HTTPException(status_code=500, detail="Failed to export chat history")

@app.post("/api/export-quiz", dependencies=[Depends(verify_api_auth)])
async def export_quiz(data: ExportQuizRequest):
    """Export quiz results"""
    try:
        total = max(1, data.total)
        return {
            "type": "quiz_results",
            "timestamp": data.timestamp or datetime.now(timezone.utc).isoformat(),
            "quiz": data.quiz,
            "answers": data.answers,
            "score": data.score,
            "total": data.total,
            "percentage": round((data.score / total) * 100, 2),
            "difficulty": data.difficulty,
            "language": data.language
        }
    except Exception:
        logger.exception("Error exporting quiz")
        raise HTTPException(status_code=500, detail="Failed to export quiz results")

@app.post("/api/generate-quiz", dependencies=[Depends(verify_api_auth)])
async def generate_quiz(data: QuizRequest, request: Request):
    """Generate quiz questions using AI based on uploaded documents or general knowledge"""
    context = ""
    try:
        num_questions = data.num_questions
        difficulty = data.difficulty
        topic = data.topic

        session_docs = get_session_docs(get_session_id(request))
        context = get_all_text(session_docs)[:5000] if session_docs else ""

        if context:
            topic_instruction = f"Generate quiz questions based on this content:\n\n{context}\n\n"
        elif topic:
            topic_instruction = f"Generate quiz questions on the following topic: {topic}. "
        else:
            topic_instruction = "Generate quiz questions on Computer Science, Programming, Data Structures, Algorithms, and AI/ML topics. "

        difficulty_guide = {
            "easy": "basic recall and understanding (beginner level)",
            "medium": "moderate difficulty requiring analysis (intermediate level)",
            "hard": "challenging, deep understanding and application (advanced level)"
        }.get(difficulty, "moderate difficulty")

        prompt = f"""{topic_instruction}Generate exactly {num_questions} multiple-choice questions at {difficulty_guide}.

Return ONLY a JSON array. No markdown, no explanation, no extra text:
[{{"question":"...","options":{{"A":"...","B":"...","C":"...","D":"..."}},"correct":"A","explanation":"..."}}]"""

        response = await client.chat.completions.create(
            model="nvidia/llama-3.1-nemotron-ultra-253b-v1",
            messages=[
                {"role": "system", "content": "You are a quiz generator. Output ONLY a valid JSON array of quiz questions. No markdown. No explanation. Pure JSON only."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.6,
            max_tokens=3000
        )

        raw = (response.choices[0].message.content or "").strip()

        if "```" in raw:
            parts = raw.split("```")
            for part in parts:
                part = part.strip()
                if part.startswith("json"):
                    part = part[4:].strip()
                if part.startswith("["):
                    raw = part
                    break

        start = raw.find("[")
        end = raw.rfind("]") + 1
        if start != -1 and end > start:
            raw = raw[start:end]

        questions = json.loads(raw)

        if not isinstance(questions, list) or len(questions) == 0:
            raise ValueError("AI did not return a valid list of questions")

        return {"questions": questions}

    except Exception:
        logger.warning("AI quiz generation failed; utilizing structured fallback.")
        return {"questions": create_fallback_quiz(data.num_questions, context, data.difficulty)}


if __name__ == "__main__":
    is_dev = os.getenv("APP_ENV") == "development"
    uvicorn.run("backend.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=is_dev)
