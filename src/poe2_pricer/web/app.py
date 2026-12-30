"""FastAPI 介面。啟動方式：`uvicorn poe2_pricer.web.app:app --no-access-log`。"""

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from poe2_pricer.appraiser.service import (
    AppraisalService,
    ImageInput,
    Realm,
    SecretInputError,
)
from poe2_pricer.config import Settings, get_settings
from poe2_pricer.mcp_server import create_server
from poe2_pricer.parser.image_preprocess import InvalidImageError, prepare_image
from poe2_pricer.parser.text_parser import TextLimitError
from poe2_pricer.redaction import redacted_server_logs
from poe2_pricer.schemas import AppraisalBatch
from poe2_pricer.trade.rate_limiter import RateLimitedError
from poe2_pricer.trade.trade2_client import TradeAPIError

WEB_DIR = Path(__file__).parent
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_TOTAL_BYTES = 60 * 1024 * 1024
# 整個請求的硬上限，在接收階段就中斷；多留的 1 MB 供文字與 multipart 標頭使用。
MAX_BODY_BYTES = MAX_TOTAL_BYTES + 1024 * 1024


def _get_service(request: Request) -> AppraisalService:
    return request.app.state.service


Service = Annotated[AppraisalService, Depends(_get_service)]


class _McpEndpoint:
    """轉交給啟動時建立的 MCP Server，與網頁共用快取、限流器與歷史紀錄。"""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await scope["app"].state.mcp.session_manager.handle_request(scope, receive, send)


async def _on_rate_limited(_: Request, error: RateLimitedError) -> JSONResponse:
    return JSONResponse(
        {"detail": str(error)},
        status_code=429,
        headers={"Retry-After": str(math.ceil(error.retry_after))},
    )


async def _on_trade_error(request: Request, error: TradeAPIError) -> JSONResponse:
    detail = _get_service(request).redact(str(error))
    return JSONResponse({"detail": detail}, status_code=502)


async def _on_secret_input(_: Request, error: SecretInputError) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=400)


async def _on_text_limit(_: Request, error: TextLimitError) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=413)


async def _on_invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """預設處理器會在 `input` 回顯原始輸入（可能是誤填的憑證），因此只保留安全的欄位。"""
    detail = [{key: entry[key] for key in ("type", "loc", "msg")} for entry in error.errors()]
    return JSONResponse({"detail": _get_service(request).redact(detail)}, status_code=422)


async def _on_unexpected_error(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse({"detail": "伺服器內部錯誤"}, status_code=500)


async def _read_images(uploads: list[UploadFile], slot: asyncio.Lock) -> list[ImageInput]:
    """驗證並視需要壓縮截圖；`slot` 讓所有請求輪流解碼，避免多張大圖同時佔用記憶體。"""
    if len(uploads) > MAX_IMAGES:
        raise HTTPException(413, f"一次最多上傳 {MAX_IMAGES} 張截圖")
    if any((upload.size or 0) > MAX_IMAGE_BYTES for upload in uploads):
        raise HTTPException(400, f"單張截圖不可超過 {MAX_IMAGE_BYTES // 1024 // 1024} MB")
    if sum(upload.size or 0 for upload in uploads) > MAX_TOTAL_BYTES:
        raise HTTPException(413, f"截圖總計不可超過 {MAX_TOTAL_BYTES // 1024 // 1024} MB")
    images = []
    for index, upload in enumerate(uploads, start=1):
        async with slot:
            try:
                image = await asyncio.to_thread(prepare_image, await upload.read())
            except InvalidImageError as error:
                raise HTTPException(400, f"截圖 #{index} 無法使用：{error}") from error
        images.append(ImageInput(image.content, image.mime_type))
    return images


def create_app(
    settings: Settings | None = None, *, http: httpx.AsyncClient | None = None
) -> FastAPI:
    """`settings` 與 `http` 供測試注入；設定在啟動時才載入，匯入模組沒有副作用。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings or get_settings()
        app.state.service = AppraisalService(app.state.settings, http=http)
        app.state.image_slot = asyncio.Lock()
        app.state.mcp = create_server(app.state.service, app.state.settings)
        app.state.mcp.streamable_http_app()  # 建立 session_manager
        try:
            with redacted_server_logs(app.state.service.redact):
                async with app.state.mcp.session_manager.run():
                    yield
        finally:
            await app.state.service.aclose()

    app = FastAPI(title="PoE2 鑑價", lifespan=lifespan, max_body_size=MAX_BODY_BYTES)
    app.add_exception_handler(RateLimitedError, _on_rate_limited)
    app.add_exception_handler(TradeAPIError, _on_trade_error)
    app.add_exception_handler(SecretInputError, _on_secret_input)
    app.add_exception_handler(TextLimitError, _on_text_limit)
    app.add_exception_handler(RequestValidationError, _on_invalid_request)
    app.add_exception_handler(Exception, _on_unexpected_error)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    # 使用 Route 而非 mount，避免 /mcp 被轉址到 /mcp/。無 session，因此只需要 POST。
    app.router.routes.append(Route("/mcp", _McpEndpoint(), methods=["POST"]))

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "templates" / "index.html")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/leagues")
    async def leagues(service: Service, realm: Realm) -> dict[str, Any]:
        return {"realm": realm, "leagues": await service.get_leagues(realm)}

    @app.post("/api/appraise")
    async def appraise(
        request: Request,
        service: Service,
        realm: Annotated[Realm | None, Form()] = None,
        league: Annotated[str, Form(max_length=100)] = "",
        text: Annotated[str, Form()] = "",
        images: Annotated[list[UploadFile], File()] = [],  # noqa: B006
    ) -> dict[str, Any]:
        """回傳 `AppraisalBatch` 的欄位，外加前端徽章使用的 `rate_limit_status`。"""
        if not text.strip() and not images:
            raise HTTPException(400, "請提供裝備文字或截圖")
        defaults: Settings = request.app.state.settings
        realm = realm or defaults.poe2_realm
        screenshots = await _read_images(images, request.app.state.image_slot)
        batch = await service.appraise(
            realm, league.strip() or defaults.poe2_league, text, screenshots
        )
        return {**batch.model_dump(), "rate_limit_status": service.rate_limit_status(realm)}

    @app.get("/api/history")
    def history(
        service: Service, limit: Annotated[int, Query(ge=1, le=500)] = 50
    ) -> list[AppraisalBatch]:
        return service.list_history(limit)

    @app.delete("/api/history/{batch_id}")
    def delete_history(service: Service, batch_id: str) -> dict[str, Any]:
        if not service.delete_batch(batch_id):
            raise HTTPException(404, "找不到這筆鑑價紀錄")
        return {"deleted": True, "batch_id": batch_id}

    return app


app = create_app()
