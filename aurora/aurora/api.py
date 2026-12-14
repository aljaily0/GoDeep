from fastapi import FastAPI, HTTPException
from .contracts import TaskSpec
from .task_manager import InMemoryTaskManager

app = FastAPI(title="AURORA Control API", version="0.1.0")
task_manager = InMemoryTaskManager()

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "aurora-control-api"}

@app.post("/tasks", status_code=201)
async def create_task(spec: TaskSpec):
    try:
        return await task_manager.create(spec)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

@app.get("/tasks")
async def list_tasks():
    return await task_manager.list()
