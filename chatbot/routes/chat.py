from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
import groq

from models.request import ChatRequest, ChatResponse
from chat.answerer import get_answer
from chat.context import CodeIndex

router = APIRouter()

_KEY_HELP = ("Chatbot Groq API key is missing or invalid. Set CHATBOT_GROQ_API_KEY in chatbot/.env "
             "and restart the chatbot.")


@router.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest, request: Request):
    store = request.app.state.store
    llm   = request.app.state.llm_client

    if body.conversation_id is None:
        # First message — context must be provided by the UI
        if not body.context:
            raise HTTPException(
                status_code=400,
                detail="context is required on the first message.",
            )
        conversation = store.create(file_path=None, context_json=CodeIndex(body.context))
    else:
        conversation = store.get(body.conversation_id)
        if conversation is None:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation '{body.conversation_id}' not found.",
            )

    try:
        reply = await run_in_threadpool(get_answer, llm, conversation, body.message)
    except groq.AuthenticationError:
        raise HTTPException(status_code=401, detail=_KEY_HELP)
    except groq.RateLimitError:
        raise HTTPException(
            status_code=429,
            detail="The AI service is busy (Groq free-tier limit). Please wait a minute and ask again.",
        )
    except groq.APIStatusError as e:
        raise HTTPException(status_code=502, detail=f"Groq API error ({e.status_code}): {e.message}")
    except groq.APIConnectionError:
        raise HTTPException(status_code=503, detail="Cannot reach the Groq API. Check the internet connection.")

    store.append_message(conversation.id, "user", body.message)
    store.append_message(conversation.id, "assistant", reply)

    return ChatResponse(reply=reply, conversation_id=conversation.id)


@router.get("/health")
async def health(request: Request):
    client = request.app.state.grpc_client
    stats  = client.health_check()
    return {
        "status": "ok",
        "module3_connected": stats["ok"],
        "module3_graph_stats": {
            "node_count": stats["node_count"],
            "edge_count": stats["edge_count"],
            "file_count": stats["file_count"],
        },
    }


@router.delete("/conversation/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request):
    store = request.app.state.store
    deleted = store.delete(conversation_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"Conversation '{conversation_id}' not found.",
        )
    return {"deleted": True, "conversation_id": conversation_id}