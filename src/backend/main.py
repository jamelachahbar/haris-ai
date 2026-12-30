from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from api.routes import router as api_router
from api.speech_routes import router as speech_router
from api.proxy_routes import router as proxy_router
from api.chart_routes import router as chart_router
from api.resource_routes import router as resource_router
from api.auth_routes import router as auth_router
from api.skills_routes import router as skills_router
from api.skill_factory_routes import router as skill_factory_router
from api.skill_eval_routes import router as skill_eval_router
from api.memory_routes import router as memory_router
from api.session_routes import router as session_router
from api.mcp_routes import router as mcp_router
from api.ingest_routes import router as ingest_router
from api.preflight_routes import router as preflight_router
from api.actions import router as actions_router
from api.proactive_routes import router as proactive_router
from auth.csrf_middleware import CSRFMiddleware
from core.config import CORS_ALLOW_ORIGINS, DEBUG, LOG_LEVEL, VERBOSE_AZURE_LOGS, SESSION_TTL_HOURS, SESSION_TTL_SECONDS, _safe_print
from core.version import VERSION
from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import os
import logging
import time

# === Initialize OpenTelemetry and Azure Monitor tracing ===
from azure.monitor.opentelemetry import configure_azure_monitor

# Configure Azure Core to use OpenTelemetry tracing for Azure SDK calls
from azure.core.settings import settings
from azure.core.tracing.ext.opentelemetry_span import OpenTelemetrySpan
settings.tracing_implementation = OpenTelemetrySpan

# Enable agent-framework built-in OpenTelemetry instrumentation.
# AzureAIClient inherits ChatTelemetryLayer which emits gen_ai.* spans/events
# only when enable_instrumentation() has been called (or ENABLE_INSTRUMENTATION=true).
# This must happen BEFORE configure_azure_monitor so the framework's telemetry
# layer is active when spans are created.
from agent_framework.observability import enable_instrumentation, configure_otel_providers
enable_instrumentation()

# Enable azure-ai-agents SDK-level telemetry instrumentation.
# AIAgentsInstrumentor patches the AgentsClient to emit gen_ai.* spans for each
# Foundry Agent API call (create_run, list_messages, etc.) — this is what populates
# the Azure AI Foundry Tracing page with Trace ID, Duration, Tokens, and Cost.
from azure.ai.agents.telemetry import AIAgentsInstrumentor
AIAgentsInstrumentor().instrument()

try:
    monitor_conn = os.getenv("AZURE_MONITOR_CONNECTION_STRING") or os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING")
    project_endpoint = os.getenv("AZURE_AI_PROJECT_ENDPOINT") or os.getenv("PROJECT_ENDPOINT")
    
    if monitor_conn:
        # === Production: Azure Monitor (Application Insights) ===
        resource_attributes = {
            "service.name": "haris-backend",
            "service.version": VERSION,
            "cloud.provider": "azure",
            "cloud.platform": "azure.ai.foundry"
        }
        
        if project_endpoint:
            try:
                project_id = project_endpoint.split('/')[-1]
                resource_attributes["ai.project.id"] = project_id
                resource_attributes["ai.project.endpoint"] = project_endpoint
            except:
                pass
        
        configure_azure_monitor(
            connection_string=monitor_conn,
            resource_attributes=resource_attributes
        )
        # Suppress OTLP exporter errors — configure_azure_monitor handles export to
        # App Insights; the framework's default OTLP metrics pipeline has no receiver
        # in production and would log ERROR on every export cycle.
        logging.getLogger("opentelemetry.exporter.otlp.proto.grpc.exporter").setLevel(logging.CRITICAL)
        _safe_print(f"✅ Azure Monitor tracing configured (agent-framework instrumentation enabled)")
        if project_endpoint:
            _safe_print(f"🔍 AI Foundry Project: {project_endpoint}")
    else:
        # === Local dev: OTLP export to AI Toolkit Agent Inspector ===
        # Exports traces to localhost OTLP endpoint (gRPC :4317) so they
        # appear in VS Code AI Toolkit's trace viewer.
        # Start the collector: VS Code Command Palette → "AI Toolkit: Open Traces"
        otel_port = int(os.getenv("OTEL_EXPORTER_PORT", "4317"))
        enable_sensitive = os.getenv("OTEL_ENABLE_SENSITIVE_DATA", "true").lower() == "true"
        try:
            configure_otel_providers(
                vs_code_extension_port=otel_port,
                enable_sensitive_data=enable_sensitive,
            )
            # Suppress OTLP exporter errors when no local collector is running
            logging.getLogger("opentelemetry.exporter.otlp.proto.grpc.exporter").setLevel(logging.CRITICAL)
            _safe_print(f"✅ Local OTLP tracing configured (localhost:{otel_port}, sensitive_data={enable_sensitive})")
            _safe_print("   View traces: VS Code → AI Toolkit → Open Traces")
        except Exception as otel_err:
            _safe_print(f"⚠️ Local OTLP setup failed (traces disabled): {otel_err}")
            print("   Install: pip install opentelemetry-exporter-otlp-proto-grpc")
except Exception as e:
    _safe_print(f"❌ Tracing setup failed: {str(e)}")

# Import OpenTelemetry for manual tracing
from opentelemetry import trace
tracer = trace.get_tracer(__name__, VERSION)

# Configure conditional logging based on environment
log_level = getattr(logging, LOG_LEVEL, logging.INFO)

# Use detailed format only in debug mode
if DEBUG:
    log_format = '%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s'
else:
    log_format = '%(asctime)s - %(levelname)s - %(message)s'

root_logger = logging.getLogger()
root_logger.setLevel(log_level)
if not any(handler.get_name() == "haris-console" for handler in root_logger.handlers):
    console_handler = logging.StreamHandler()
    console_handler.set_name("haris-console")
    console_handler.setFormatter(logging.Formatter(log_format))
    root_logger.addHandler(console_handler)

# Set specific loggers to appropriate levels
if VERBOSE_AZURE_LOGS and DEBUG:
    # Detailed Azure logging only when explicitly requested
    logging.getLogger("azure").setLevel(logging.DEBUG)
    logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.DEBUG)
    logging.getLogger("azure.identity").setLevel(logging.DEBUG)
    logging.getLogger("azure.ai.projects").setLevel(logging.DEBUG)
else:
    # Quieter Azure logging for production
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
    logging.getLogger("azure.identity").setLevel(logging.WARNING)
    logging.getLogger("azure.ai.projects").setLevel(logging.INFO)

# Always keep these at INFO to avoid noise
logging.getLogger("openai").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.INFO)
logging.getLogger("httpcore").setLevel(logging.INFO)

logger = logging.getLogger(__name__)
if DEBUG:
    logger.info(f"🚀 Starting Haris Backend with {LOG_LEVEL} logging enabled (Debug mode)")
else:
    logger.info("🚀 Starting Haris Backend")

app = FastAPI(title="Haris Backend", openapi_url=None, docs_url=None)

# Add request logging middleware with OpenTelemetry tracing
@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = str(time.time())
    
    # Create a trace span for the HTTP request
    with tracer.start_as_current_span(f"http_request_{request.method}_{request.url.path}") as span:
        # Add request attributes to the span
        span.set_attribute("http.method", request.method)
        span.set_attribute("http.url", str(request.url))
        span.set_attribute("http.path", request.url.path)
        span.set_attribute("request.id", request_id)
        
        logger.info(f"📥 [{request_id}] {request.method} {request.url.path}")
        start_time = time.time()
        
        try:
            response = await call_next(request)
            
            # For streaming responses, don't measure time here - let the generator handle it
            if hasattr(response, 'media_type') and response.media_type == "text/event-stream":
                logger.info(f"📤 [{request_id}] Streaming response started")
                # Don't add timing attributes - the streaming generator will handle this
                span.set_attribute("http.status_code", response.status_code)
                span.set_attribute("success", response.status_code < 400)
                span.set_attribute("http.streaming", True)
            else:
                process_time = time.time() - start_time
                # Add response attributes to the span
                span.set_attribute("http.status_code", response.status_code)
                span.set_attribute("http.response_time_ms", process_time * 1000)
                span.set_attribute("success", response.status_code < 400)
                logger.info(f"📤 [{request_id}] Status: {response.status_code} | Duration: {process_time:.3f}s")
            
            return response
            
        except Exception as e:
            process_time = time.time() - start_time
            
            # Record error in span
            span.set_attribute("http.response_time_ms", process_time * 1000)
            span.set_attribute("success", False)
            span.set_attribute("error.type", type(e).__name__)
            span.set_attribute("error.message", str(e))
            span.record_exception(e)
            
            logger.error(f"❌ [{request_id}] Error: {str(e)} | Duration: {process_time:.3f}s")
            raise

# Exports are private and served only by the authenticated/signed API.
_backend_dir = os.path.dirname(os.path.abspath(__file__))
static_dir = os.path.join(_backend_dir, "static", "charts")
os.makedirs(static_dir, exist_ok=True)
app.mount("/static/charts", StaticFiles(directory=static_dir, follow_symlink=False), name="charts")

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add CSRF protection middleware
app.add_middleware(CSRFMiddleware, required_header="X-Requested-With")

app.include_router(auth_router)
app.include_router(api_router)
app.include_router(speech_router)
app.include_router(proxy_router)
app.include_router(chart_router)
app.include_router(resource_router)
app.include_router(skills_router)
app.include_router(skill_factory_router)
app.include_router(skill_eval_router)
app.include_router(memory_router)
app.include_router(session_router)
app.include_router(mcp_router)
app.include_router(ingest_router)
app.include_router(preflight_router)
app.include_router(actions_router)
app.include_router(proactive_router)

_mcp_http_enabled = os.getenv("HARIS_MCP_HTTP_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
_mcp_http_server = None
if _mcp_http_enabled:
    from mcp_server.server import create_http_app, mcp as _mcp_http_server

    app.mount("/mcp", create_http_app(), name="haris-mcp")

# A2A protocol endpoints — FUTURE: uncomment when A2A is ready for production
# from a2a_server.app import mount_a2a
# mount_a2a(app)

# Initialize authentication session store
from auth.memory_session_store import MemorySessionStore
from auth.dependencies import set_session_store

# Create and configure session store
session_store = MemorySessionStore(session_ttl_hours=SESSION_TTL_HOURS)
set_session_store(session_store)

# Periodic session cleanup interval (half the TTL, minimum 5 minutes)
_CLEANUP_INTERVAL_SECONDS = max(300, SESSION_TTL_SECONDS // 2)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup + periodic session cleanup + shutdown."""
    from core.persistence_policy import environment
    from core.persistence_readiness import validate_app_persistence
    app.state.persistence_ready = False
    await asyncio.to_thread(validate_app_persistence)
    app.state.persistence_ready = True
    with tracer.start_as_current_span("application_startup") as span:
        span.set_attribute("service.name", "haris-backend")
        span.set_attribute("environment", environment())
        logger.info("🚀 Haris Backend started successfully with tracing enabled")
        logger.info(f"🔒 Session-based authentication enabled (TTL: {SESSION_TTL_HOURS}h)")
        logger.info(f"🧹 Session cleanup interval: {_CLEANUP_INTERVAL_SECONDS}s")

        # Verify agent prompt file is accessible
        from core.config import get_prompt_path, AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME
        prompt_path = get_prompt_path(AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME)
        if os.path.exists(prompt_path):
            size = os.path.getsize(prompt_path)
            logger.info(f"✅ Agent prompt file OK: {prompt_path} ({size:,} bytes)")
        else:
            logger.error(f"❌ Agent prompt file MISSING: {prompt_path} — agent will use fallback instructions!")
            # List the directory to help debug
            prompt_dir = os.path.dirname(prompt_path)
            if os.path.isdir(prompt_dir):
                logger.error(f"   Directory {prompt_dir} contains: {os.listdir(prompt_dir)}")
            else:
                logger.error(f"   Directory {prompt_dir} does NOT exist!")

    # Start periodic cleanup task
    async def _session_cleanup_loop():
        from services.agent_runner import cleanup_expired_sessions
        while True:
            await asyncio.sleep(_CLEANUP_INTERVAL_SECONDS)
            try:
                removed = cleanup_expired_sessions()
                if removed:
                    logger.info(f"🧹 Periodic cleanup: {removed} expired session(s) removed")
            except Exception as e:
                logger.error(f"Session cleanup error: {e}")

    cleanup_task = asyncio.create_task(_session_cleanup_loop())
    from services.scheduler.runner import start_job_worker, start_scheduler, stop_scheduler

    scheduler_tasks = start_job_worker() + start_scheduler()
    async with AsyncExitStack() as exit_stack:
        if _mcp_http_server is not None:
            await exit_stack.enter_async_context(_mcp_http_server.session_manager.run())
        yield
    app.state.persistence_ready = False
    cleanup_task.cancel()
    await stop_scheduler(scheduler_tasks)
    # Close pooled MCP connections
    from mcp_handlers.connection_pool import mcp_pool, run_on_mcp_loop
    await run_on_mcp_loop(mcp_pool.close_all())
    logger.info("🛑 Haris Backend shutting down, cleanup task cancelled")

app.router.lifespan_context = lifespan

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
