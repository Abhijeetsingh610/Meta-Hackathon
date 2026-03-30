"""
FastAPI server for the DataClean environment.
=============================================
Exposes HTTP + WebSocket endpoints following the OpenEnv spec.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Dict

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..models import DataCleanAction, DataCleanObservation, DataCleanState
from .environment import DataCleanEnvironment

logger = logging.getLogger("dataclean_env")
logging.basicConfig(level=logging.INFO)

MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT_ENVS", "100"))


# ---------------------------------------------------------------------------
# Request / response helpers
# ---------------------------------------------------------------------------
class ResetRequest(BaseModel):
    task_name: str = Field("easy", description="easy | medium | hard")


class StepRequest(BaseModel):
    action_type: str
    row_index: int | None = None
    column_name: str | None = None
    new_value: str | None = None


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("DataClean environment server starting")
    yield
    logger.info("DataClean environment server shutting down")


app = FastAPI(
    title="DataClean Environment",
    description="OpenEnv-compliant data-quality cleaning environment",
    version="1.0.0",
    lifespan=lifespan,
)


# Shared environment for HTTP (stateless-ish, one per worker)
_http_env = DataCleanEnvironment()

# Per-WebSocket session environments
_ws_sessions: Dict[int, DataCleanEnvironment] = {}


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/metadata")
async def metadata():
    return {
        "name": "dataclean_env",
        "description": "OpenEnv data-quality cleaning environment — train AI agents to fix real-world dirty datasets",
        "version": "1.0.0",
        "tasks": ["easy", "medium", "hard"],
    }


@app.get("/schema")
async def schema():
    return {
        "action": DataCleanAction.model_json_schema(),
        "observation": DataCleanObservation.model_json_schema(),
        "state": DataCleanState.model_json_schema(),
    }


@app.post("/mcp")
async def mcp(request: dict | None = None):
    """Minimal MCP JSON-RPC endpoint for spec compliance."""
    req_id = request.get("id", 1) if request else 1
    method = request.get("method", "") if request else ""
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "reset",
                        "description": "Reset the environment with a task (easy/medium/hard)",
                        "inputSchema": ResetRequest.model_json_schema(),
                    },
                    {
                        "name": "step",
                        "description": "Execute a data-cleaning action",
                        "inputSchema": DataCleanAction.model_json_schema(),
                    },
                ]
            },
        }
    return {"jsonrpc": "2.0", "id": req_id, "result": {}}


@app.post("/reset")
async def http_reset(body: ResetRequest | None = None):
    task_name = body.task_name if body else "easy"
    result = _http_env.reset(task_name)
    return JSONResponse(content=result)


@app.post("/step")
async def http_step(body: StepRequest):
    action = DataCleanAction(
        action_type=body.action_type,
        row_index=body.row_index,
        column_name=body.column_name,
        new_value=body.new_value,
    )
    result = _http_env.step(action)
    return JSONResponse(content=result)


@app.get("/state")
async def http_state():
    return JSONResponse(content=_http_env.state)


# ---------------------------------------------------------------------------
# WebSocket endpoint (primary protocol for OpenEnv)
# ---------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if len(_ws_sessions) >= MAX_CONCURRENT:
        await websocket.close(code=1013, reason="Server at capacity")
        return

    await websocket.accept()
    session_id = id(websocket)
    env = DataCleanEnvironment()
    _ws_sessions[session_id] = env

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json(
                    {"type": "error", "code": "INVALID_JSON", "message": "Could not parse JSON"}
                )
                continue

            msg_type = data.get("type", "")

            if msg_type == "reset":
                task_name = data.get("task_name", "easy")
                result = env.reset(task_name)
                await websocket.send_json({"type": "observation", **result})

            elif msg_type == "step":
                action_data = data.get("action", data)
                action = DataCleanAction(
                    action_type=action_data.get("action_type", "noop"),
                    row_index=action_data.get("row_index"),
                    column_name=action_data.get("column_name"),
                    new_value=action_data.get("new_value"),
                )
                result = env.step(action)
                await websocket.send_json({"type": "observation", **result})

            elif msg_type == "state":
                await websocket.send_json({"type": "state", **env.state})

            elif msg_type == "close":
                break

            else:
                await websocket.send_json(
                    {"type": "error", "code": "UNKNOWN_TYPE", "message": f"Unknown message type: {msg_type}"}
                )

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected (session %s)", session_id)
    except Exception as exc:
        logger.exception("WebSocket error (session %s): %s", session_id, exc)
    finally:
        _ws_sessions.pop(session_id, None)


def run():
    """Entry point for `project.scripts` (openenv serve / uv run server)."""
    import uvicorn

    port = int(os.getenv("PORT", "7860"))
    host = os.getenv("HOST", "0.0.0.0")
    workers = int(os.getenv("WORKERS", "1"))
    uvicorn.run(
        "dataclean_env.server.app:app",
        host=host,
        port=port,
        workers=workers,
    )
