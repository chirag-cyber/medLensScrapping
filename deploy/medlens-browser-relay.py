"""Pair a signed GitHub runner with the local Playwright client for its run."""

import asyncio
from dataclasses import dataclass
import hmac
from http import HTTPStatus
import json
import os
import re
from uuid import uuid4

import jwt
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from medlens_identity import workflow_run

MAX_FRAME = 8 * 1024 * 1024
LOCAL_KEY = f"Bearer {os.environ['MEDLENS_BROWSER_LOCAL_KEY']}"


@dataclass
class BrowserRun:
    worker: ServerConnection
    client: ServerConnection | None = None
    session: str = ""


runs: dict[str, BrowserRun] = {}


async def authenticate_worker(connection, request):
    if request.path != "/browser":
        return connection.respond(HTTPStatus.NOT_FOUND, "Unknown path\n")
    try:
        run_id, _ = await asyncio.to_thread(workflow_run, request.headers.get("Authorization", ""))
    except jwt.PyJWKClientConnectionError:
        return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Identity provider unavailable\n")
    except (jwt.PyJWTError, ValueError, TypeError, RecursionError, KeyError):
        return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
    connection.medlens_run_id = run_id


async def worker_socket(socket):
    run_id = socket.medlens_run_id
    if run_id in runs:
        await socket.close(1008, "A browser is already registered for this run")
        return
    run = runs[run_id] = BrowserRun(socket)
    try:
        await socket.send(json.dumps(["ready"]))
        async for frame in socket:
            session, kind, content = json.loads(frame)
            client = run.client
            if client is None or run.session != session:
                continue
            try:
                if kind == "data" and isinstance(content, str):
                    await client.send(content)
                elif kind == "close":
                    await client.close(1011, "Runner browser disconnected")
            except ConnectionClosed:
                pass
    finally:
        runs.pop(run_id, None)
        if run.client is not None:
            await run.client.close(1011, "GitHub runner disconnected")


def authenticate_client(connection, request):
    run_id = request.path.removeprefix("/")
    authorization = request.headers.get("Authorization", "")
    if not hmac.compare_digest(authorization.encode(), LOCAL_KEY.encode()):
        return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
    if not re.fullmatch(r"[0-9]{1,24}", run_id) or run_id not in runs:
        return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "GitHub browser unavailable\n")
    connection.medlens_run_id = run_id


async def browser_socket(socket):
    run = runs.get(socket.medlens_run_id)
    if run is None or run.client is not None:
        await socket.close(1013, "GitHub browser unavailable")
        return
    session = uuid4().hex
    run.client, run.session = socket, session
    try:
        await run.worker.send(json.dumps([session, "open", ""]))
        async for frame in socket:
            if not isinstance(frame, str):
                await socket.close(1003, "Only Playwright text frames are supported")
                return
            await run.worker.send(json.dumps([session, "data", frame]))
    except ConnectionClosed:
        pass
    finally:
        run.client, run.session = None, ""
        try:
            await run.worker.send(json.dumps([session, "close", ""]))
        except ConnectionClosed:
            pass


async def main():
    options = dict(compression=None, max_size=MAX_FRAME, max_queue=4, close_timeout=3)
    async with (
        serve(worker_socket, "127.0.0.1", 8752, process_request=authenticate_worker, **options),
        serve(browser_socket, "127.0.0.1", 8753, process_request=authenticate_client, **options),
    ):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
