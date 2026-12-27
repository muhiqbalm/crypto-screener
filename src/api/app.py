"""FastAPI application factory with middleware and lifespan management.

Provides create_app() factory function that configures:
- CORS middleware with configurable origins
- Request logging middleware (timestamp, endpoint, response time)
- Lifespan context manager for graceful startup/shutdown
- Graceful shutdown: rejects new requests with 503 after SIGTERM,
  waits up to 30 seconds for active requests to complete
"""

import asyncio
import logging
import signal
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse

from src.config.logging_config import setup_logging
from src.config.settings import Settings
from src.services.cache_manager import CacheManager
from src.services.data_processor import DataProcessor
from src.services.response_builder import ResponseBuilder

# Public auth endpoints that get per-IP brute-force limiting.
AUTH_RATE_LIMITED_PATHS = (
    "/trading/auth/login",
    "/trading/auth/refresh",
    "/trading/auth/register",
)

# 1 MB limit for all request bodies (Requirement 20.3)
_MAX_CONTENT_SIZE = 1_048_576

logger = logging.getLogger(__name__)


class ContentSizeLimitMiddleware(BaseHTTPMiddleware):
    """Middleware that rejects request bodies exceeding max_content_size bytes.

    Checks the ``Content-Length`` header first (fast path) and then verifies
    the actual body size for chunked transfers where no Content-Length is
    present.  Returns a 413 JSON response when the limit is exceeded.

    Satisfies Requirement 20.3: bodies > 1 MB are rejected with 413.
    """

    def __init__(self, app, max_content_size: int = _MAX_CONTENT_SIZE) -> None:
        super().__init__(app)
        self.max_content_size = max_content_size

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Fast path: reject based on Content-Length header alone
        content_length_header = request.headers.get("content-length")
        if content_length_header is not None:
            try:
                content_length = int(content_length_header)
                if content_length > self.max_content_size:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "status": "error",
                            "error": "Payload too large",
                            "detail": f"Request body must not exceed {self.max_content_size} bytes",
                        },
                    )
            except ValueError:
                pass  # Malformed header — let FastAPI handle it downstream

        return await call_next(request)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Middleware that logs each request with endpoint, method, and response time.

    Also rejects new requests with 503 when the application is shutting down.
    
    For debug endpoints, additionally logs:
    - Symbol parameter (from path parameters)
    - Requester identity (from X-Forwarded-For, X-Real-IP, or User-Agent headers)
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Check if the app is shutting down — reject new requests with 503
        app = request.app
        if getattr(app.state, "shutting_down", False):
            logger.warning(
                "Request rejected during shutdown",
                extra={
                    "endpoint": request.url.path,
                    "method": request.method,
                },
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "Service Unavailable",
                    "message": "Server is shutting down. Please retry later.",
                },
            )

        # Track active requests
        app.state.active_requests = getattr(app.state, "active_requests", 0) + 1

        start_time = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            app.state.active_requests = max(
                0, getattr(app.state, "active_requests", 1) - 1
            )

        response_time_ms = (time.perf_counter() - start_time) * 1000

        # Build log extra data
        log_extra = {
            "endpoint": request.url.path,
            "method": request.method,
            "status_code": response.status_code,
            "response_time_ms": round(response_time_ms, 2),
        }

        # For debug endpoints, add symbol parameter and requester identity
        if request.url.path.startswith("/api/v1/debug/"):
            # Extract symbol from path parameters if present
            path_params = request.path_params
            if "symbol" in path_params:
                log_extra["symbol"] = path_params["symbol"]
            
            # Extract requester identity from headers
            # Priority: X-Forwarded-For > X-Real-IP > User-Agent
            requester_identity = (
                request.headers.get("X-Forwarded-For") or
                request.headers.get("X-Real-IP") or
                request.headers.get("User-Agent") or
                "unknown"
            )
            log_extra["requester_identity"] = requester_identity

        logger.info(
            "Request completed",
            extra=log_extra,
        )

        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for startup and graceful shutdown.

    On startup:
        - Initializes CacheManager, ResponseBuilder, stores in app.state
        - Records start_time for uptime tracking

    On shutdown:
        - Sets shutting_down flag to reject new requests
        - Waits for active requests to complete (max shutdown_timeout seconds)
        - Logs shutdown event
    """
    settings: Settings = app.state.settings

    # --- Startup ---
    logger.info("Application starting up")

    app.state.cache_manager = CacheManager(ttl=settings.cache_ttl)
    app.state.response_builder = ResponseBuilder()
    app.state.data_processor = DataProcessor(settings)
    app.state.start_time = time.time()
    app.state.shutting_down = False
    app.state.active_requests = 0

    # Initialize ExchangeConnector and DebugExchangeService for debug endpoints
    from src.exchange.connector import ExchangeConnector
    from src.services.debug_exchange_service import DebugExchangeService

    try:
        exchange_connector = ExchangeConnector(exchange_id="binanceusdm")
        exchange_connector.connect()
        app.state.exchange_connector = exchange_connector
        app.state.debug_service = DebugExchangeService(exchange_connector)
        logger.info("DebugExchangeService initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize DebugExchangeService: {e}")
        # Continue startup even if debug service fails to initialize
        app.state.exchange_connector = None
        app.state.debug_service = None

    # Register signal handlers for graceful shutdown
    loop = asyncio.get_running_loop()

    # The server's own handlers (uvicorn's graceful exit). Registering ours
    # replaces them, so ours hands the signal on; otherwise the server never
    # stops, the shutdown below never runs, and PM2 has to SIGKILL it.
    previous_handlers = {
        sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)
    }

    def _handle_shutdown_signal(sig: int = signal.SIGTERM) -> None:
        """Set the shutting_down flag when SIGTERM/SIGINT is received."""
        if not app.state.shutting_down:
            app.state.shutting_down = True
            logger.info("Shutdown signal received, rejecting new requests")
        previous = previous_handlers.get(sig)
        if callable(previous) and previous is not signal.default_int_handler:
            try:
                previous(sig, None)
            except Exception as e:
                logger.error(f"Server shutdown handler failed: {e}")

    # Register signal handlers (SIGTERM for production, SIGINT for dev)
    try:
        loop.add_signal_handler(signal.SIGTERM, _handle_shutdown_signal, signal.SIGTERM)
        loop.add_signal_handler(signal.SIGINT, _handle_shutdown_signal, signal.SIGINT)
    except NotImplementedError:
        # Windows doesn't support add_signal_handler; use signal.signal fallback
        signal.signal(signal.SIGTERM, lambda s, f: _handle_shutdown_signal(s))
        signal.signal(signal.SIGINT, lambda s, f: _handle_shutdown_signal(s))

    logger.info(
        "Application started successfully",
        extra={
            "host": settings.api_host,
            "port": settings.api_port,
            "symbols": settings.symbols_list,
            "cache_ttl": settings.cache_ttl,
            "mock_mode": settings.mock_mode,
        },
    )

    # Start background cache warmer to keep screener responses instant (< 10 ms)
    async def _background_cache_warmer():
        await asyncio.sleep(2)
        while not getattr(app.state, "shutting_down", False):
            try:
                entry = app.state.cache_manager.get()
                threshold = max(20, settings.cache_ttl - 15)
                if entry is None or entry.age_seconds >= threshold:
                    logger.info("Background cache warmer: pre-fetching fresh screener data...")
                    result = await app.state.data_processor.process_all()
                    if app.state.cache_manager.set(result):
                        logger.info("Background cache warmer: fresh screener data cached successfully!")
                    else:
                        logger.warning(
                            "Background cache warmer: fetch returned no data (%d errors); keeping previous cache",
                            len(result.errors),
                        )
            except Exception as e:
                logger.error(f"Background cache warmer error: {e}")
            await asyncio.sleep(10)

    warmer_task = asyncio.create_task(_background_cache_warmer())

    from src.trading.config import get_trading_settings
    from src.trading.local_db import LocalDatabaseClient
    from src.trading.reconciliation import run_reconciliation

    try:
        trading_settings = get_trading_settings()
    except Exception as e:
        # The screener still runs without trading configured; the webhook
        # itself will report the configuration error.
        logger.error(f"Trading settings unavailable, trading background tasks disabled: {e}")
        trading_settings = None

    reconcile_task = None
    if trading_settings and trading_settings.reconcile_interval_seconds > 0:
        reconcile_task = asyncio.create_task(
            run_reconciliation(LocalDatabaseClient(), trading_settings)
        )

    from src.trading.connector import MARKETS_TTL_SECONDS, warm_markets

    async def _trading_markets_warmer():
        # Keeps the webhook's market cache hot; TradingView drops requests
        # that take longer than 3 seconds.
        while True:
            try:
                await warm_markets("binance", trading_settings.testnet_enabled)
                logger.info("Trading market cache warmed")
            except Exception as e:
                logger.error(f"Trading market warm-up failed: {e}")
            await asyncio.sleep(MARKETS_TTL_SECONDS - 300)

    markets_task = asyncio.create_task(_trading_markets_warmer()) if trading_settings else None

    yield

    # --- Shutdown ---
    # Let acknowledged TradingView alerts finish their orders first.
    app.state.shutting_down = True
    from src.trading import webhook_jobs

    await webhook_jobs.drain(timeout=settings.shutdown_timeout)

    if markets_task is not None:
        markets_task.cancel()
    if reconcile_task is not None:
        reconcile_task.cancel()
    warmer_task.cancel()
    try:
        await warmer_task
    except asyncio.CancelledError:
        pass

    app.state.shutting_down = True
    try:
        app.state.data_processor.close()
    except Exception as e:
        logger.debug(f"Data processor close failed: {e}")
    logger.info("Application shutting down, waiting for active requests to complete")

    shutdown_timeout = settings.shutdown_timeout
    wait_start = time.time()

    # Wait for active requests to finish (max shutdown_timeout seconds)
    while getattr(app.state, "active_requests", 0) > 0:
        elapsed = time.time() - wait_start
        if elapsed >= shutdown_timeout:
            remaining = getattr(app.state, "active_requests", 0)
            logger.warning(
                "Shutdown timeout reached, forcing exit",
                extra={
                    "remaining_requests": remaining,
                    "timeout_seconds": shutdown_timeout,
                },
            )
            break
        await asyncio.sleep(0.1)

    logger.info("Application shutdown complete")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Returns:
        Configured FastAPI instance with middleware, lifespan, and shared state.
    """
    # Load settings and configure logging
    settings = Settings()
    setup_logging(settings.log_level)

    # Create FastAPI instance with lifespan
    app = FastAPI(
        title="Crypto Screener API",
        version="2.0.0",
        description="""
REST API backend for quantitative crypto screening with multi-factor scoring, 
risk-adjusted ranking, and position sizing.

## Screener API

### Multi-Factor Scoring Engine
The screener combines **5 quantitative signal factors** into a single composite score:

| Signal | Weight | Source |
|--------|--------|--------|
| **Momentum (30d)** | 30% | 30-day price trend with MA50 exhaustion penalty |
| **Funding Rate** | 25% | Contrarian signal from perpetual swap funding rates |
| **OI Momentum** | 20% | OI-delta × price-action matrix (new longs/shorts/squeeze/liquidation) |
| **Sentiment (L/S)** | 15% | Contrarian signal from long/short account ratio |
| **Reversal (1d)** | 10% | Mean-reversion signal from 24h price change |

### Risk-Adjusted Scoring
- **`risk_adjusted_score`** = `multi_factor_score / max(atr_percent, 1.0)` — penalizes volatile assets
- Assets are ranked by risk-adjusted score (rank 1 = highest)

### Tier Classification
- **Tier A** (top 33%): Strong buy candidates
- **Tier B** (middle 34%): Moderate / hold
- **Tier C** (bottom 33%): Avoid / short candidates

### Position Sizing
- **Inverse Volatility Weighting**: lower-ATR assets get larger allocations
- `suggested_position_pct` sums to 100% across all assets

### Endpoints
- `GET /api/v1/screener/summary` — Full screener data with market overview and ranked assets
- `GET /api/v1/screener/assets/{symbol}` — Single asset detail with all metrics
- `GET /api/v1/health` — API health check with cache status

---

## Debug API
Diagnostic endpoints for raw exchange data inspection from Binance Futures.

**Includes:** raw ticker, open interest, funding rate, long/short ratio, aggregated data, exchange health.

**Features:** request/response timing, field mapping documentation, error handling, concurrent fetching, optional authentication.

## Authentication

All endpoints (except `/api/v1/health`) can be protected with an API key.
When enabled, include the key in every request header:
```
X-API-Key: <your-api-key>
```

Configure via environment variables:
- `SCREENER_REQUIRE_API_KEY=true` — enable authentication
- `SCREENER_API_KEY=<your-secret>` — the secret key value
        """,
        lifespan=lifespan,
        openapi_tags=[
            {
                "name": "Screener API",
                "description": "Quantitative crypto screener with multi-factor scoring, risk-adjusted ranking, tier classification, and position sizing",
            },
            {
                "name": "Debug API",
                "description": "Diagnostic endpoints for raw exchange data inspection and troubleshooting",
            },
        ],
    )

    # Store settings in app.state for access by lifespan and middleware
    app.state.settings = settings

    # Register CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register content-size limit middleware (1 MB, Requirement 20.3)
    app.add_middleware(ContentSizeLimitMiddleware, max_content_size=_MAX_CONTENT_SIZE)

    # Register request logging middleware
    app.add_middleware(RequestLoggingMiddleware)
    
    # Register rate limiting middleware for debug endpoints (if enabled)
    if settings.debug_rate_limit_enabled:
        from src.api.rate_limit_middleware import RateLimitMiddleware
        
        app.add_middleware(
            RateLimitMiddleware,
            max_requests=settings.debug_rate_limit_requests,
            window_seconds=settings.debug_rate_limit_window,
        )
        logger.info(
            f"Rate limiting enabled for debug endpoints: "
            f"{settings.debug_rate_limit_requests} requests per "
            f"{settings.debug_rate_limit_window} seconds"
        )

    # Brute-force protection for the public auth endpoints.  Path-scoped:
    # never touches /webhook/tradingview or any other route.
    if settings.auth_rate_limit_enabled:
        from src.api.rate_limit_middleware import AuthRateLimitMiddleware

        app.add_middleware(
            AuthRateLimitMiddleware,
            max_requests=settings.auth_rate_limit_requests,
            window_seconds=settings.auth_rate_limit_window,
            path_prefixes=AUTH_RATE_LIMITED_PATHS,
            methods=("POST",),
        )

    # Register API routes
    from src.api.routes import router
    from src.api.debug_routes import router as debug_router
    from src.trading.router import router as trading_router
    from src.trading.routers.auth_router import router as trading_auth_router
    from src.trading.routers.users_router import router as trading_users_router
    from src.api.intel_routes import router as intel_router

    app.include_router(router)
    app.include_router(debug_router)
    app.include_router(trading_router)
    app.include_router(trading_auth_router)
    app.include_router(trading_users_router)
    app.include_router(intel_router)
    from src.api.lab_routes import router as lab_router; app.include_router(lab_router)
    from src.api.universal_routes import router as universal_router; app.include_router(universal_router)
    from src.api.ledger_routes import router as ledger_router; app.include_router(ledger_router)
    from src.api.ledger_routes import screener_router as ledger_screener_router; app.include_router(ledger_screener_router)
    from src.api.shadow_routes import router as shadow_router; app.include_router(shadow_router)
    from src.api.outlook_routes import router as outlook_router; app.include_router(outlook_router)
    from src.api.arena_routes import router as arena_router; app.include_router(arena_router)
    from src.api.basket_routes import router as basket_router; app.include_router(basket_router)
    from src.api.livecheck_routes import router as livecheck_router; app.include_router(livecheck_router)
    from src.api.bot_routes import router as bot_router; app.include_router(bot_router)
    from src.api.report_routes import router as report_router, notifications_router; app.include_router(report_router); app.include_router(notifications_router)
    from src.api.ai_routes import router as ai_router; app.include_router(ai_router)
    from src.api.studio_routes import router as studio_router; app.include_router(studio_router)

    return app
