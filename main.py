"""Pacioli — FastAPI backend with human-in-the-loop approval."""

import ast
import asyncio
import contextvars
import ipaddress
import logging
import json
import math
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date as Date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import aiosqlite
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel, field_validator
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi.responses import JSONResponse

import config
import db
import ai_client
import ledger_engine
import report_engine
from models import Proposal, OperationType

# ── Logging ───────────────────────────────────────────────────────
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(request_id)s] %(name)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# Inject request_id into log format
class _RequestIdFilter(logging.Filter):
    def filter(self, record):
        record.request_id = _request_id.get("-")
        return True

# On the handlers: a logger's own filters skip records from child loggers.
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_RequestIdFilter())

# Serialises ledger writes with their snapshot bookkeeping (approve / restore).
_ledger_write_lock = asyncio.Lock()

# ── Rate limiting ──────────────────────────────────────────────────
limiter = Limiter(key_func=get_remote_address)

AccountType = Literal["checking", "savings", "credit", "cash", "investment"]
Frequency = Literal["weekly", "biweekly", "monthly", "quarterly", "yearly"]
TaxTag = Literal["deductible", "non-deductible", "business", "personal", "capital_gains"]

# ── Input sanitisation ────────────────────────────────────────────
_ROLE_TAGS = re.compile(r"\[(SYSTEM|ASSISTANT|INST|USER)\]", re.IGNORECASE)
_INJECTION = re.compile(
    r"\b(ignore|disregard|forget)\s+(all\s+)?(previous|above|prior)\b",
    re.IGNORECASE,
)


def sanitize_input(text: str) -> str:
    text = _ROLE_TAGS.sub("", text)
    if _INJECTION.search(text):
        logger.warning("Possible prompt-injection attempt detected.")
    return text[: config.MAX_INPUT_LENGTH].strip()


def fiscal_warnings(actions) -> list[str]:
    """Flag insert_row transactions dated outside the configured fiscal year (item 1.3)."""
    fiscal_year = config.FISCAL_YEAR or datetime.now().year
    seen: set[str] = set()
    warnings: list[str] = []
    for a in actions:
        if a.operation == OperationType.INSERT_ROW and a.values:
            date_val = a.values[0]
            if isinstance(date_val, str) and date_val[:4].isdigit():
                if int(date_val[:4]) != fiscal_year and date_val not in seen:
                    seen.add(date_val)
                    warnings.append(
                        f"Transaction dated {date_val} is outside fiscal year "
                        f"{fiscal_year}."
                    )
    return warnings


def _trim_for_context(history: list[dict], max_chars: int = 600) -> list[dict]:
    """Cap each chat turn before resending it to the model.

    Assistant turns can include whole rendered report tables; re-feeding those
    verbatim bloats the prompt for no benefit. Keep role + a bounded snippet.
    """
    trimmed = []
    for m in history:
        content = m["content"]
        if len(content) > max_chars:
            content = content[:max_chars] + " …[truncated]"
        trimmed.append({"role": m["role"], "content": content})
    return trimmed


def _render_ai_report(report: dict) -> str:
    """Fallback renderer when the report type can't be computed locally."""
    text = f"**{report.get('title', 'Report')}**\n\n"
    for section in report.get("sections") or []:
        text += f"### {section.get('heading', '')}\n"
        for line in section.get("lines") or []:
            acct = line.get("account", "")
            num = line.get("account_number", "")
            amt = float(str(line.get("amount") or 0).replace(",", "").replace("$", ""))
            text += f"  - {acct} ({num}): ${amt:,.2f}\n"
        text += "\n"
    text += "\n_Note: figures could not be recomputed from the ledger; shown as estimated by the AI._"
    return text


# ── Lifespan ──────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    Path("data").mkdir(exist_ok=True)
    await db.init_db()
    logger.info("Database initialised.")

    # Seed the live ledger from the committed template on first run. The live
    # file holds real financial data and is gitignored; the template is the
    # clean starting workbook shipped with the repo.
    ledger_p = Path(ledger_engine.LEDGER_PATH)
    template_p = Path(config.LEDGER_TEMPLATE_PATH)
    if not ledger_p.exists() and template_p.exists():
        ledger_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(template_p, ledger_p)
        logger.info("Seeded ledger from template → %s", ledger_p)

    # Backup ledger on startup (keep last 10)
    if ledger_p.exists():
        backups = sorted(Path("data").glob("ledger_backup_*.xlsx"))
        for old in backups[:-10]:
            old.unlink(missing_ok=True)
        backup_name = f"data/ledger_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        shutil.copy2(ledger_engine.LEDGER_PATH, backup_name)
        logger.info("Ledger backed up → %s", backup_name)

    # Background task: expire stale proposals every 5 min
    cleanup_task = asyncio.create_task(db.cleanup_stale_proposals())

    yield

    cleanup_task.cancel()


# ── App ───────────────────────────────────────────────────────────
app = FastAPI(
    title="Pacioli",
    version="2.0.0",
    lifespan=lifespan,
    description="Human-in-the-loop AI-powered ledger management.",
)
app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please slow down."},
    )

# No CORS headers: the UI is served from this origin, and allowing others would
# let any website read the books of a local, password-less install.

@app.middleware("http")
async def block_cross_site_writes(request: Request, call_next):
    """Browsers send simple POSTs cross-site without a preflight, so withholding
    CORS alone would not stop another page from approving a proposal."""
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    if site is None and origin is not None:
        # Browsers omit Sec-Fetch-Site on plain http outside localhost (LAN use).
        if urlsplit(origin).netloc != request.headers.get("host"):
            site = "cross-site"
    if request.method not in ("GET", "HEAD", "OPTIONS") and site in ("cross-site", "same-site"):
        return JSONResponse(status_code=403, content={"detail": "Cross-site request blocked."})
    return await call_next(request)


def _trusted_host(host: str) -> bool:
    """A rebound DNS name is same-origin to the browser, so check the Host."""
    try:
        name = urlsplit("//" + host).hostname or ""
        if name == "localhost" or name.endswith(".localhost") or name in config.ALLOWED_HOSTS:
            return True
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


@app.middleware("http")
async def block_unknown_hosts(request: Request, call_next):
    host = request.headers.get("host")
    if not config.APP_PASSWORD and host and not _trusted_host(host):
        return JSONResponse(status_code=403, content={
            "detail": "Unknown host name. Add it to ALLOWED_HOSTS or set APP_PASSWORD."
        })
    return await call_next(request)


from fastapi.staticfiles import StaticFiles
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    rid = uuid.uuid4().hex[:8]
    _request_id.set(rid)
    t0 = time.time()
    response = await call_next(request)
    ms = (time.time() - t0) * 1000
    logger.info("<%s %s> %d  %.0fms", request.method, request.url.path,
                response.status_code, ms)
    response.headers["X-Request-ID"] = rid
    return response


# ── Request/Response models ───────────────────────────────────────
class ChatRequest(BaseModel):
    message: str

    @field_validator("message")
    @classmethod
    def not_empty(cls, v):
        if not v.strip():
            raise ValueError("Message cannot be empty")
        return v.strip()


class ChatResponse(BaseModel):
    assistant_message: str
    proposal_id: int | None = None
    proposal_summary: str | None = None


class ProposalDetail(BaseModel):
    id: int
    status: str
    justification: str
    actions: list[dict]
    user_message: str
    created_at: str
    validation_notes: list[str] = []
    highlight_cells: dict[str, list[str]] = {}
    undone: bool = False


class ApprovalResponse(BaseModel):
    success: bool
    message: str
    change_log: list[str] | None = None


# ── Authentication ─────────────────────────────────────────────────
async def require_auth(request: Request):
    """Check X-API-Key header or ?key= query param against APP_PASSWORD.

    When APP_PASSWORD is empty (default), auth is disabled — zero-config for
    local development.
    """
    if not config.APP_PASSWORD:
        return
    key = request.headers.get("X-API-Key") or request.query_params.get("key")
    if key != config.APP_PASSWORD:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key. Set X-API-Key header.",
        )


# ── API Endpoints ─────────────────────────────────────────────────

@app.get("/api/health", summary="System health check")
async def health_check():
    db_ok = False
    try:
        async with aiosqlite.connect(db.DB_PATH) as conn:
            await conn.execute("SELECT 1")
            db_ok = True
    except Exception:
        pass
    return {
        "status": "ok" if db_ok else "degraded",
        "database": "connected" if db_ok else "error",
        "ai_model": config.AI_MODEL,
        "ledger_exists": Path(ledger_engine.LEDGER_PATH).exists(),
    }


@app.post("/api/chat", response_model=ChatResponse,
          summary="Send a message to Pacioli")
@limiter.limit(config.CHAT_RATE_LIMIT)
async def chat(request: Request, chat_req: ChatRequest,
               _auth: None = Depends(require_auth)):
    """
    Full lifecycle:
    1. Sanitise & store user message
    2. Build ledger context + history
    3. Call Gemini with retry on validation errors
    4. Validate & store proposal
    5. Return acknowledgement + proposal_id
    """
    if len(chat_req.message) > config.MAX_INPUT_LENGTH:
        raise HTTPException(400, f"Message exceeds {config.MAX_INPUT_LENGTH} characters")
    clean_msg = sanitize_input(chat_req.message)

    await db.insert_chat_message("user", clean_msg)
    history = await db.get_chat_history(limit=20)
    ledger_summary = ledger_engine.get_ledger_summary()
    chart_summary = ledger_engine.get_chart_text()

    last_error: str | None = None

    for attempt in range(config.MAX_RETRIES + 1):
        user_msg = clean_msg
        if last_error and attempt > 0:
            user_msg = (
                f"{clean_msg}\n\n"
                f"[SYSTEM FEEDBACK — fix these validation errors and retry:]\n"
                f"{last_error}\n\n"
                "Remember: write_cell needs cell_ref+new_value; "
                "insert_row needs row_index+values; debits must equal credits."
            )

        try:
            ai_response = await ai_client.call_model(
                ledger_summary=ledger_summary,
                chart_summary=chart_summary,
                chat_history=_trim_for_context(history[:-1]) if attempt == 0 else [],
                user_message=user_msg,
            )
        except Exception as e:
            logger.error("AI call failed: %s", e)
            err_msg = (
                "I'm having trouble connecting to the AI right now. "
                "Please try again in a moment."
            )
            await db.insert_chat_message("assistant", err_msg)
            return ChatResponse(assistant_message=err_msg)

        # Handle list responses (Gemini sometimes wraps in array)
        if isinstance(ai_response, list) and len(ai_response) > 0:
            ai_response = ai_response[0] if isinstance(ai_response[0], dict) else {"report": {"title": "Report"}}

        # ── Report (read-only, numbers computed from the ledger) ───
        if isinstance(ai_response, dict) and "report" in ai_response:
            report = ai_response["report"]
            # Compute the report from real ledger data — never trust AI numbers (item 4.1).
            try:
                computed = report_engine.generate(report.get("title", ""), clean_msg)
            except Exception as e:
                logger.error("Report computation failed: %s", e)
                computed = None

            if computed:
                report_text = report_engine.render_markdown(computed)
            else:
                # Unknown report type — fall back to the AI's structure.
                try:
                    report_text = _render_ai_report(report)
                except (AttributeError, TypeError, ValueError) as e:
                    logger.error("Unreadable AI report: %s", e)
                    report_text = ("The AI response was not in the expected format. "
                                   "Please try rephrasing.")

            await db.insert_chat_message("assistant", report_text)
            return ChatResponse(assistant_message=report_text)

        # ── Transaction proposal ──────────────────────────────────
        if not isinstance(ai_response, dict):
            msg = "The AI response was not in the expected format. Please try rephrasing."
            await db.insert_chat_message("assistant", msg)
            return ChatResponse(assistant_message=msg)
        proposal_data = ai_response.get("proposal")
        if not isinstance(proposal_data, dict):
            if proposal_data is not None:
                msg = "The AI response was not in the expected format. Please try rephrasing."
            else:
                msg = "I could not form a clear proposal. Could you rephrase your request?"
            await db.insert_chat_message("assistant", msg)
            return ChatResponse(assistant_message=msg)

        try:
            validated = Proposal(**proposal_data)
            actions = [a.model_dump() for a in validated.actions]
            # Dry run, so the model can fix what approval would refuse.
            ledger_engine.validate_actions(actions)
            last_error = None
            break
        except Exception as e:
            last_error = str(e)
            if attempt == config.MAX_RETRIES:
                msg = (
                    "I'm having trouble generating a valid proposal. "
                    "Could you rephrase your request more simply?\n\n"
                    f"_(Technical detail: {e})_"
                )
                await db.insert_chat_message("assistant", msg)
                return ChatResponse(assistant_message=msg)
            continue

    # ── Equation check ────────────────────────────────────────────
    eq = validated.accounting_equation_check
    if not eq.balance_confirmed:
        msg = (
            "I could not confirm the accounting equation balances. "
            "I won't submit this proposal. Please verify your instruction."
        )
        await db.insert_chat_message("assistant", msg)
        return ChatResponse(assistant_message=msg)

    # ── Fiscal-period check (non-blocking warnings, item 1.3) ──────
    warnings = fiscal_warnings(validated.actions)

    # ── Store proposal ────────────────────────────────────────────
    ledger_engine.record_expected(actions)
    proposal_id = await db.create_proposal(
        user_message=clean_msg,
        ai_reasoning=validated.justification,
        actions=actions,
        validation_notes=warnings,
    )

    warn_text = ("\n\n⚠️ " + " ".join(warnings)) if warnings else ""
    ack = (
        f"I've prepared a proposed edit for your review. (Proposal #{proposal_id})\n\n"
        f"**Summary:** {validated.summary}\n"
        f"**Reasoning:** {validated.justification}{warn_text}\n\n"
        "Please review the changes in the right panel and approve or reject."
    )
    await db.insert_chat_message("assistant", ack, proposal_id=proposal_id)

    return ChatResponse(
        assistant_message=ack,
        proposal_id=proposal_id,
        proposal_summary=validated.summary,
    )


def _parse_notes(raw) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


@app.get("/api/proposals", summary="List recent proposals")
async def list_proposals(limit: int = 10, offset: int = 0,
                         _auth: None = Depends(require_auth)):
    proposals, total = await db.get_proposals(limit=min(limit, 50), offset=max(0, offset))
    return {"proposals": proposals, "total": total}


def _describe_new_value(act: dict) -> str:
    """Human-readable form of exactly what approving an action will write."""
    def row(values):
        return " | ".join("" if v is None else str(v) for v in values)

    if act["operation"] == "insert_row":
        return row(act.get("values") or [])
    if act["operation"] == "write_range":
        return "; ".join(row(r) for r in act.get("values_2d") or [])
    if act["operation"] == "write_formula":
        return act.get("formula") or ""
    value = act.get("new_value")
    return "" if value is None else str(value)


@app.get("/api/proposals/{proposal_id}", response_model=ProposalDetail,
         summary="Fetch a proposal for preview")
async def get_proposal(proposal_id: int,
                       _auth: None = Depends(require_auth)):
    proposal = await db.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(404, "Proposal not found")

    audit = await db.get_audit_entries(proposal_id)
    preview_actions = []
    for idx, act in enumerate(proposal["actions"]):
        old_val = act.get("old_value")
        if proposal["status"] == "executed" and idx in audit:
            # The live cell already holds the new value.
            old_val = audit[idx]["old_value"]
        elif act.get("cell_ref") and act["operation"] in ("write_cell", "write_formula"):
            wb = ledger_engine.get_workbook(data_only=True)
            try:
                if act["sheet"] in wb.sheetnames:
                    old_val = wb[act["sheet"]][act["cell_ref"]].value
            except Exception:
                old_val = "N/A"
            finally:
                wb.close()
        preview_actions.append({
            **act,
            "old_value_display": old_val,
            "new_value_display": _describe_new_value(act),
        })

    # Build highlight map: sheet → list of cell refs that will change
    highlight_cells: dict[str, list[str]] = {}
    for act in proposal["actions"]:
        sheet = act.get("sheet", "")
        cell = act.get("cell_ref")
        if cell:
            highlight_cells.setdefault(sheet, []).append(cell)

    return ProposalDetail(
        id=proposal["id"],
        status=proposal["status"],
        justification=proposal.get("ai_reasoning", ""),
        actions=preview_actions,
        user_message=proposal["user_message"],
        created_at=proposal["created_at"],
        validation_notes=_parse_notes(proposal.get("validation_notes")),
        highlight_cells=highlight_cells,
        undone=-1 in audit,
    )


def _audit_value(act: dict):
    for key in ("new_value", "formula", "values", "values_2d"):
        value = act.get(key)
        if value is not None:
            if isinstance(value, list):
                return json.dumps(value, ensure_ascii=False)
            return value
    return None


@app.post("/api/proposals/{proposal_id}/approve", response_model=ApprovalResponse,
          summary="Approve and execute a proposal")
async def approve_proposal(proposal_id: int,
                           _auth: None = Depends(require_auth)):
    proposal = await db.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(404, "Proposal not found")

    # Atomic status transition — prevents double-approval race condition
    approved = await db.approve_proposal_atomic(proposal_id)
    if not approved:
        raise HTTPException(
            409, f"Proposal is already '{proposal['status']}', not 'pending'."
        )

    async with _ledger_write_lock:
        try:
            # The snapshot is captured inside the lock by execute_actions, so it is a
            # consistent pre-execution state for undo.
            old_values: list = []
            snapshot, change_log = ledger_engine.execute_actions(
                proposal["actions"], old_values)
        except ledger_engine.LockTimeout:
            # Nothing was written (the atomic save never ran); let the user retry.
            await db.reset_proposal_pending(proposal_id)
            raise HTTPException(
                409, "The ledger is busy right now. Please try again in a moment."
            )
        except Exception as e:
            logger.error("Execution failed for proposal %d: %s", proposal_id, e)
            await db.update_proposal_status(proposal_id, "failed", str(e))
            await db.insert_chat_message(
                "assistant",
                f"Proposal #{proposal_id} execution failed: {e}",
                proposal_id=proposal_id,
            )
            return ApprovalResponse(success=False, message=f"Execution failed: {e}")

        await db.save_snapshot(proposal_id, snapshot)
    # Persist an audit trail of what was executed (item 2.9)
    for idx, act in enumerate(proposal["actions"]):
        await db.insert_audit_log(
            proposal_id=proposal_id,
            action_index=idx,
            sheet=act.get("sheet", ""),
            cell_ref=act.get("cell_ref"),
            old_value=(json.dumps(old_values[idx], ensure_ascii=False, default=str)
                       if isinstance(old_values[idx], list) else old_values[idx]),
            new_value=_audit_value(act),
        )
    await db.insert_chat_message(
        "assistant",
        f"Proposal #{proposal_id} approved and executed. "
        f"Changes: {'; '.join(change_log)}",
        proposal_id=proposal_id,
    )
    return ApprovalResponse(
        success=True,
        message="Proposal executed successfully.",
        change_log=change_log,
    )


@app.post("/api/proposals/{proposal_id}/reject", response_model=ApprovalResponse,
          summary="Reject a proposal")
async def reject_proposal(proposal_id: int,
                          _auth: None = Depends(require_auth)):
    proposal = await db.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(404, "Proposal not found")
    # Atomic: a concurrent approval must not be relabelled as rejected.
    if not await db.reject_proposal_atomic(proposal_id):
        current = await db.get_proposal(proposal_id)
        raise HTTPException(409, f"Proposal is '{current['status']}', not 'pending'.")
    await db.insert_chat_message(
        "assistant",
        f"Proposal #{proposal_id} rejected. No edits were made to the ledger.",
        proposal_id=proposal_id,
    )
    return ApprovalResponse(success=True, message="Proposal rejected.")


@app.post("/api/proposals/{proposal_id}/restore", response_model=ApprovalResponse,
          summary="Restore the ledger to its state before this proposal (undo)")
async def restore_proposal(proposal_id: int,
                           _auth: None = Depends(require_auth)):
    """Roll the ledger back to the snapshot taken before this proposal executed."""
    proposal = await db.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(404, "Proposal not found")

    async with _ledger_write_lock:
        snapshot = await db.get_snapshot(proposal_id)
        if snapshot is None:
            raise HTTPException(404, "No snapshot available for this proposal.")

        # A snapshot is the whole workbook, so restoring an older one would also
        # silently erase every change approved after it.
        newer = await db.get_newer_snapshot_proposal(proposal_id)
        if newer is not None:
            raise HTTPException(
                409, f"Undo proposal #{newer} first: it was applied after this one."
            )

        try:
            ledger_engine.restore_snapshot(snapshot)
        except Exception as e:
            logger.error("Restore failed for proposal %d: %s", proposal_id, e)
            raise HTTPException(500, f"Restore failed: {e}")
        await db.delete_snapshot(proposal_id)

    await db.insert_audit_log(
        proposal_id=proposal_id, action_index=-1, sheet="*",
        cell_ref=None, old_value="executed", new_value="restored",
    )
    await db.insert_chat_message(
        "assistant",
        f"Ledger restored to the state before proposal #{proposal_id}.",
        proposal_id=proposal_id,
    )
    return ApprovalResponse(
        success=True,
        message=f"Ledger restored to before proposal #{proposal_id}.",
    )


@app.get("/api/ledger/preview", summary="Read-only preview of a ledger sheet")
async def ledger_preview(sheet: str = "GeneralLedger", limit: int = 50,
                         _auth: None = Depends(require_auth)):
    """Return the header row + first N data rows of a sheet as JSON (item 1.7)."""
    try:
        wb = ledger_engine.get_workbook(data_only=True)
    except Exception as e:
        raise HTTPException(500, f"Could not open ledger: {e}")
    try:
        if sheet not in wb.sheetnames:
            raise HTTPException(404, f"Sheet '{sheet}' not found.")
        ws = wb[sheet]
        max_col = ws.max_column or 1
        headers = [str(ws.cell(1, c).value or "") for c in range(1, max_col + 1)]
        rows = []
        for r in range(2, min(ws.max_row, 1 + max(1, limit)) + 1):
            rows.append([
                ws.cell(r, c).value for c in range(1, max_col + 1)
            ])
        return {"sheet": sheet, "sheets": wb.sheetnames,
                "headers": headers, "rows": rows}
    finally:
        wb.close()


@app.get("/api/chat/history", summary="Return full chat history")
async def get_history(_auth: None = Depends(require_auth)):
    history = await db.get_chat_history(limit=100)
    return {"messages": history}


@app.get("/api/audit", summary="Return audit log entries")
async def get_audit(limit: int = 50,
                    _auth: None = Depends(require_auth)):
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(limit, 200),)
        )
        rows = await cursor.fetchall()
    return {"entries": [dict(r) for r in rows]}


@app.get("/api/ledger/download", summary="Download the current ledger file")
async def download_ledger(_auth: None = Depends(require_auth)):
    if not Path(ledger_engine.LEDGER_PATH).exists():
        raise HTTPException(404, "Ledger file not found.")
    return FileResponse(
        ledger_engine.LEDGER_PATH,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="ledger.xlsx",
    )


def _parse_transaction_row(new_value: str) -> dict:
    """Parse a stringified insert_row values list into named fields.

    GeneralLedger columns: Date, Ref, Description, Account, AccountName, Debit, Credit, Balance
    """
    try:
        try:
            vals = json.loads(new_value)
        except json.JSONDecodeError:
            # Rows written by earlier versions hold a Python repr of the list.
            vals = ast.literal_eval(new_value)
        # A write_range block is a list of rows, not one transaction.
        if not isinstance(vals, list) or any(isinstance(v, list) for v in vals):
            return {}
        return {
            "date": str(vals[0]) if len(vals) > 0 else "",
            "ref": str(vals[1]) if len(vals) > 1 else "",
            "description": str(vals[2]) if len(vals) > 2 else "",
            "account": str(vals[3]) if len(vals) > 3 else "",
            "account_name": str(vals[4]) if len(vals) > 4 else "",
            "debit": vals[5] if len(vals) > 5 else 0,
            "credit": vals[6] if len(vals) > 6 else 0,
        }
    except (ValueError, SyntaxError, TypeError, IndexError):
        return {}


@app.get("/api/transactions", summary="List executed transactions from audit log")
async def get_transactions(limit: int = 50, search: str = "",
                           _auth: None = Depends(require_auth)):
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        query = """
            SELECT a.*, p.user_message, p.created_at as proposal_date
            FROM audit_log a
            LEFT JOIN proposals p ON a.proposal_id = p.id
            WHERE a.action_index >= 0
              AND a.proposal_id NOT IN
                  (SELECT proposal_id FROM audit_log WHERE action_index = -1)
        """
        params = []
        if search:
            query += " AND (a.new_value LIKE ? OR p.user_message LIKE ?)"
            params.extend([f"%{search}%", f"%{search}%"])
        query += " ORDER BY a.id DESC LIMIT ?"
        params.append(min(limit, 200))
        cursor = await conn.execute(query, params)
        rows = await cursor.fetchall()

    transactions = []
    for r in rows:
        d = dict(r)
        parsed = _parse_transaction_row(d.get("new_value") or "")
        d["date"] = parsed.get("date", "")
        d["account"] = parsed.get("account_name", "") or parsed.get("account", "")
        d["debit"] = parsed.get("debit", 0)
        d["credit"] = parsed.get("credit", 0)
        d["description"] = parsed.get("description", "") or d.get("user_message", "")
        transactions.append(d)
    return {"transactions": transactions}


def _safe_cells(row: list) -> list:
    """Stop spreadsheets running exported text as a formula."""
    def safe(value):
        if not isinstance(value, str) or not value.startswith(("=", "+", "-", "@", "\t", "\r")):
            return value
        try:
            float(value)
            return value
        except ValueError:
            return "'" + value
    return [safe(v) for v in row]


@app.get("/api/reports/{report_type}/csv", summary="Download report as CSV")
async def download_report_csv(report_type: str,
                              _auth: None = Depends(require_auth)):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    # Map URL slug to internal name
    type_map = {
        "trial-balance": "trial_balance",
        "income-statement": "income_statement",
        "balance-sheet": "balance_sheet",
    }
    internal_type = type_map.get(report_type, report_type)

    if internal_type == "trial_balance":
        report = report_engine.trial_balance()
        rows = report.get("rows", [])
        headers = ["Account", "Name", "Debit", "Credit"]
        data = [[r["account"], r["name"], r["debit"], r["credit"]] for r in rows]
        data.append(["", "TOTAL", report["total_debit"], report["total_credit"]])
    elif internal_type == "income_statement":
        report = report_engine.income_statement()
        rows = report.get("revenue", []) + report.get("expenses", [])
        headers = ["Account", "Name", "Amount"]
        data = [[r["account"], r["name"], r["amount"]] for r in rows]
        data.append(["", "Net Income", report["net_income"]])
    elif internal_type == "balance_sheet":
        report = report_engine.balance_sheet()
        sections = report.get("assets", []) + report.get("liabilities", []) + report.get("equity", [])
        headers = ["Account", "Name", "Amount"]
        data = [[r["account"], r["name"], r["amount"]] for r in sections]
        data.append(["", "Total Assets", report["total_assets"]])
        data.append(["", "Total Liabilities + Equity", report["total_liabilities"] + report["total_equity"]])
    else:
        raise HTTPException(404, f"Unknown report type: {report_type}")

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(_safe_cells(row) for row in data)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={report_type}.csv"},
    )


@app.get("/api/reports/{report_type}/xlsx", summary="Download report as XLSX")
async def download_report_xlsx(report_type: str,
                               _auth: None = Depends(require_auth)):
    from openpyxl import Workbook
    from fastapi.responses import StreamingResponse
    import io

    type_map = {
        "trial-balance": "trial_balance",
        "income-statement": "income_statement",
        "balance-sheet": "balance_sheet",
    }
    internal_type = type_map.get(report_type, report_type)

    wb = Workbook()
    ws = wb.active

    if internal_type == "trial_balance":
        report = report_engine.trial_balance()
        ws.title = "Trial Balance"
        ws.append(["Account", "Name", "Debit", "Credit"])
        for r in report.get("rows", []):
            ws.append(_safe_cells([r["account"], r["name"], r["debit"], r["credit"]]))
        ws.append(["", "TOTAL", report["total_debit"], report["total_credit"]])
    elif internal_type == "income_statement":
        report = report_engine.income_statement()
        ws.title = "Income Statement"
        ws.append(["Account", "Name", "Amount"])
        for r in report.get("revenue", []):
            ws.append(_safe_cells([r["account"], r["name"], r["amount"]]))
        ws.append(["", "Total Revenue", report["total_revenue"]])
        ws.append([])
        for r in report.get("expenses", []):
            ws.append(_safe_cells([r["account"], r["name"], r["amount"]]))
        ws.append(["", "Total Expenses", report["total_expenses"]])
        ws.append(["", "Net Income", report["net_income"]])
    elif internal_type == "balance_sheet":
        report = report_engine.balance_sheet()
        ws.title = "Balance Sheet"
        ws.append(["Account", "Name", "Amount"])
        ws.append(["--- Assets ---", "", ""])
        for r in report.get("assets", []):
            ws.append(_safe_cells([r["account"], r["name"], r["amount"]]))
        ws.append(["", "Total Assets", report["total_assets"]])
        ws.append([])
        ws.append(["--- Liabilities ---", "", ""])
        for r in report.get("liabilities", []):
            ws.append(_safe_cells([r["account"], r["name"], r["amount"]]))
        ws.append(["", "Total Liabilities", report["total_liabilities"]])
        ws.append([])
        ws.append(["--- Equity ---", "", ""])
        for r in report.get("equity", []):
            ws.append(_safe_cells([r["account"], r["name"], r["amount"]]))
        ws.append(["", "Net Income", report["net_income"]])
        ws.append(["", "Total Equity", report["total_equity"]])
        ws.append(["", "Total L+E", report["total_liabilities"] + report["total_equity"]])
    else:
        raise HTTPException(404, f"Unknown report type: {report_type}")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={report_type}.xlsx"},
    )


@app.get("/api/transactions/csv", summary="Download transactions as CSV")
async def download_transactions_csv(_auth: None = Depends(require_auth)):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute("""
            SELECT a.*, p.user_message, p.created_at as proposal_date
            FROM audit_log a
            LEFT JOIN proposals p ON a.proposal_id = p.id
            WHERE a.action_index >= 0
              AND a.proposal_id NOT IN
                  (SELECT proposal_id FROM audit_log WHERE action_index = -1)
            ORDER BY a.id DESC
        """)
        rows = await cursor.fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Description", "Account", "Debit", "Credit", "Proposal"])
    for r in rows:
        parsed = _parse_transaction_row(r["new_value"] or "")
        writer.writerow(_safe_cells([
            parsed.get("date", ""),
            parsed.get("description", "") or r["user_message"],
            parsed.get("account_name", "") or parsed.get("account", ""),
            parsed.get("debit", 0),
            parsed.get("credit", 0),
            r["proposal_id"],
        ]))
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=transactions.csv"},
    )


# ── Personal Bookkeeping Endpoints ────────────────────────────

async def _require_accounts(*account_ids: int):
    """SQLite foreign keys are off: stop money going to a missing account."""
    active = {a["id"] for a in await db.get_accounts()}
    if not set(account_ids) <= active:
        raise HTTPException(404, "Account not found")


@app.get("/api/accounts", summary="List all accounts")
async def list_accounts(_auth: None = Depends(require_auth)):
    accounts = await db.get_accounts()
    # Add computed balance to each account
    for acc in accounts:
        acc["balance"] = await db.get_account_balance(acc["id"])
    return {"accounts": accounts}


@app.post("/api/accounts", summary="Create an account")
async def create_account_endpoint(name: str, acc_type: AccountType, currency: str = "USD",
                                   _auth: None = Depends(require_auth)):
    existing = await db.get_account_by_name(name)
    if existing and existing["is_active"]:
        raise HTTPException(409, f"An account named '{name}' already exists")
    if existing:
        # Removal only hides an account, so adding the name again restores it.
        acc_id = existing["id"]
        await db.restore_account(acc_id, acc_type, currency)
    else:
        acc_id = await db.create_account(name, acc_type, currency)
    return {"id": acc_id, "name": name, "type": acc_type}


@app.put("/api/accounts/{account_id}", summary="Update an account")
async def update_account_endpoint(account_id: int, name: str = None,
                                   acc_type: AccountType = None,
                                   _auth: None = Depends(require_auth)):
    existing = await db.get_account_by_name(name) if name is not None else None
    if existing and existing["id"] != account_id:
        removed = "" if existing["is_active"] else " (removed)"
        raise HTTPException(409, f"An account{removed} is already named '{name}'")
    await db.update_account(account_id, name, acc_type)
    return {"success": True}


@app.delete("/api/accounts/{account_id}", summary="Deactivate an account")
async def delete_account_endpoint(account_id: int, _auth: None = Depends(require_auth)):
    await db.delete_account(account_id)
    return {"success": True}


@app.get("/api/categories", summary="List all categories")
async def list_categories(_auth: None = Depends(require_auth)):
    cats = await db.get_categories()
    return {"categories": cats}


@app.post("/api/categories", summary="Create a category")
async def create_category_endpoint(name: str, parent_id: int = None, icon: str = "",
                                    _auth: None = Depends(require_auth)):
    # UNIQUE(name, parent_id) does not apply when parent_id is NULL.
    if any(c["name"] == name and c["parent_id"] == parent_id
           for c in await db.get_categories()):
        raise HTTPException(409, f"Category '{name}' already exists")
    cat_id = await db.create_category(name, parent_id, icon)
    return {"id": cat_id, "name": name}


@app.put("/api/categories/{category_id}", summary="Update a category")
async def update_category_endpoint(category_id: int, name: str = None, icon: str = None,
                                    _auth: None = Depends(require_auth)):
    categories = await db.get_categories()
    current = next((c for c in categories if c["id"] == category_id), None)
    if current and any(c["name"] == name and c["parent_id"] == current["parent_id"]
                       and c["id"] != category_id for c in categories):
        raise HTTPException(409, f"Category '{name}' already exists")
    await db.update_category(category_id, name, icon)
    return {"success": True}


@app.get("/api/transactions/list", summary="List transactions with filters")
async def list_transactions(limit: int = 50, offset: int = 0,
                            account_id: int = None, category_id: int = None,
                            _auth: None = Depends(require_auth)):
    txs = await db.get_transactions(limit, offset, account_id, category_id)
    return {"transactions": txs}


@app.post("/api/transactions/{tx_id}/categorize", summary="Assign category to transaction")
async def categorize_transaction(tx_id: int, category_id: int,
                                  _auth: None = Depends(require_auth)):
    tx = await db.get_transaction(tx_id)
    if not tx:
        raise HTTPException(404, "Transaction not found")
    await db.update_transaction_category(tx_id, category_id)
    # Learn from this categorization
    if tx.get("description"):
        await db.learn_rule(tx["description"], category_id)
    return {"success": True}


@app.get("/api/rules", summary="List categorization rules")
async def list_rules(_auth: None = Depends(require_auth)):
    rules = await db.get_rules()
    return {"rules": rules}


@app.post("/api/rules", summary="Create a categorization rule")
async def create_rule_endpoint(pattern: str, category_id: int, account_id: int = None,
                                _auth: None = Depends(require_auth)):
    rule_id = await db.create_rule(pattern, category_id, account_id)
    return {"id": rule_id}


@app.put("/api/rules/{rule_id}", summary="Update a rule")
async def update_rule_endpoint(rule_id: int, pattern: str = None, category_id: int = None,
                                _auth: None = Depends(require_auth)):
    async with db._conn() as conn:
        fields, vals = [], []
        if pattern is not None:
            fields.append("pattern = ?")
            vals.append(pattern.lower())
        if category_id is not None:
            fields.append("category_id = ?")
            vals.append(category_id)
        if fields:
            vals.append(rule_id)
            await conn.execute(f"UPDATE categorization_rules SET {', '.join(fields)} WHERE id = ?", vals)
    return {"success": True}


@app.delete("/api/rules/{rule_id}", summary="Delete a rule")
async def delete_rule_endpoint(rule_id: int, _auth: None = Depends(require_auth)):
    await db.delete_rule(rule_id)
    return {"success": True}


# ── Recurring Transactions ────────────────────────────────────

@app.get("/api/recurring", summary="List recurring transactions")
async def list_recurring(_auth: None = Depends(require_auth)):
    items = await db.get_recurring()
    return {"recurring": items}


@app.post("/api/recurring", summary="Create recurring transaction")
async def create_recurring_endpoint(account_id: int, description: str,
                                     tx_type: Literal["income", "expense"],
                                     frequency: Frequency, next_date: Date,
                                     category_id: int = None,
                                     amount: float = Query(..., allow_inf_nan=False),
                                     _auth: None = Depends(require_auth)):
    await _require_accounts(account_id)
    rid = await db.create_recurring(account_id, category_id, description, amount, tx_type,
                                    frequency, next_date.isoformat())
    return {"id": rid}


@app.put("/api/recurring/{recurring_id}", summary="Update recurring transaction")
async def update_recurring_endpoint(recurring_id: int, description: str = None,
                                     amount: float = Query(None, allow_inf_nan=False),
                                     frequency: Frequency = None,
                                     next_date: Date = None, is_active: int = None,
                                     category_id: int = None, account_id: int = None,
                                     _auth: None = Depends(require_auth)):
    if account_id is not None:
        await _require_accounts(account_id)
    next_date = next_date.isoformat() if next_date else None
    kwargs = {k: v for k, v in {"description": description, "amount": amount,
              "frequency": frequency, "next_date": next_date, "is_active": is_active,
              "category_id": category_id, "account_id": account_id}.items() if v is not None}
    await db.update_recurring(recurring_id, **kwargs)
    return {"success": True}


@app.delete("/api/recurring/{recurring_id}", summary="Deactivate recurring transaction")
async def delete_recurring_endpoint(recurring_id: int, _auth: None = Depends(require_auth)):
    await db.delete_recurring(recurring_id)
    return {"success": True}


@app.post("/api/recurring/{recurring_id}/execute", summary="Execute a recurring transaction now")
async def execute_recurring_endpoint(recurring_id: int, _auth: None = Depends(require_auth)):
    items = await db.get_recurring()
    item = None
    for r in items:
        if r["id"] == recurring_id:
            item = r
            break
    if not item:
        raise HTTPException(404, "Recurring transaction not found")
    if not item["is_active"]:
        raise HTTPException(409, "This recurring transaction is paused")
    await _require_accounts(item["account_id"])
    today = datetime.utcnow().strftime("%Y-%m-%d")
    # Balances are a plain SUM(amount), so money going out must be negative.
    amount = abs(item["amount"])
    if item["type"] == "expense":
        amount = -amount
    await db.insert_transaction(
        proposal_id=None, account_id=item["account_id"], category_id=item["category_id"],
        date=today, description=item["description"], amount=amount,
        tx_type=item["type"],
    )
    try:
        due = Date.fromisoformat(item["next_date"]).isoformat()
    except ValueError:
        due = today  # saved before dates were validated
    await db.advance_recurring(recurring_id, item["frequency"], due, after=today)
    return {"success": True, "message": f"Executed: {item['description']}"}


# ── Budgets ───────────────────────────────────────────────────

@app.get("/api/budgets", summary="List budgets for a month")
async def list_budgets(year: int = None, month: int = None,
                       _auth: None = Depends(require_auth)):
    if not year or not month:
        now = datetime.utcnow()
        year, month = now.year, now.month
    budgets = await db.get_budget_status(year, month)
    return {"budgets": budgets, "year": year, "month": month}


@app.post("/api/budgets", summary="Set budget for a category")
async def set_budget_endpoint(category_id: int,
                               amount: float = Query(..., allow_inf_nan=False),
                               year: int = None, month: int = None,
                               _auth: None = Depends(require_auth)):
    if not year or not month:
        now = datetime.utcnow()
        year, month = now.year, now.month
    bid = await db.set_budget(category_id, amount, year, month)
    return {"id": bid}


@app.delete("/api/budgets/{budget_id}", summary="Remove a budget")
async def delete_budget_endpoint(budget_id: int, _auth: None = Depends(require_auth)):
    await db.delete_budget(budget_id)
    return {"success": True}


# ── Transfers ─────────────────────────────────────────────────

@app.post("/api/transfers", summary="Create a transfer between accounts")
async def create_transfer_endpoint(from_account_id: int, to_account_id: int,
                                    description: str,
                                    amount: float = Query(..., allow_inf_nan=False),
                                    date: str = None,
                                    _auth: None = Depends(require_auth)):
    if from_account_id == to_account_id:
        raise HTTPException(400, "Cannot transfer to the same account")
    if amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    if not date:
        date = datetime.utcnow().strftime("%Y-%m-%d")
    await _require_accounts(from_account_id, to_account_id)
    pair_id = await db.create_transfer(from_account_id, to_account_id, amount, description, date)
    return {"transfer_pair_id": pair_id, "success": True}


# ── Export & Backup ───────────────────────────────────────────

@app.get("/api/export/csv", summary="Export all transactions as CSV")
async def export_transactions_csv(_auth: None = Depends(require_auth)):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    txs = await db.get_transactions(limit=-1)  # SQLite: no limit
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Description", "Account", "Category", "Amount", "Type", "Reference"])
    for tx in txs:
        writer.writerow(_safe_cells([
            tx.get("date", ""), tx.get("description", ""),
            tx.get("account_name", ""), tx.get("category_name", ""),
            tx.get("amount", 0), tx.get("type", ""),
            tx.get("reference", ""),
        ]))
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=transactions.csv"},
    )


@app.get("/api/export/json", summary="Export all data as JSON")
async def export_data_json(_auth: None = Depends(require_auth)):
    from fastapi.responses import JSONResponse
    accounts = await db.get_accounts()
    for a in accounts:
        a["balance"] = await db.get_account_balance(a["id"])
    categories = await db.get_categories()
    transactions = await db.get_transactions(limit=-1)
    rules = await db.get_rules()
    recurring = await db.get_recurring()
    return JSONResponse({
        "accounts": accounts,
        "categories": categories,
        "transactions": transactions,
        "rules": rules,
        "recurring": recurring,
        "budgets": await db.get_all_rows("budgets"),
        "tax_tags": await db.get_all_rows("tax_tags"),
        "reminders": await db.get_all_rows("reminders"),
        "csv_profiles": await db.get_all_rows("csv_profiles"),
    }, headers={"Content-Disposition": "attachment; filename=pacioli-export.json"})


@app.get("/api/backups", summary="List available backups")
async def list_backups(_auth: None = Depends(require_auth)):
    import glob as glob_mod
    backups = sorted(glob_mod.glob("data/ledger_backup_*.xlsx"), reverse=True)
    return {"backups": [Path(b).name for b in backups[:config.BACKUP_MAX_COUNT]]}


# ── Reminders ────────────────────────────────────────────────

@app.get("/api/reminders", summary="List upcoming reminders")
async def list_reminders(_auth: None = Depends(require_auth)):
    reminders = await db.get_reminders()
    return {"reminders": reminders}


@app.post("/api/reminders", summary="Create a reminder")
async def create_reminder_endpoint(title: str, due_date: str,
                                    amount: float = Query(None, allow_inf_nan=False),
                                    recurring_id: int = None, notify_days: int = 3,
                                    _auth: None = Depends(require_auth)):
    rid = await db.create_reminder(title, due_date, amount, recurring_id, notify_days)
    return {"id": rid}


@app.put("/api/reminders/{reminder_id}/complete", summary="Mark reminder complete")
async def complete_reminder_endpoint(reminder_id: int, _auth: None = Depends(require_auth)):
    await db.complete_reminder(reminder_id)
    return {"success": True}


@app.delete("/api/reminders/{reminder_id}", summary="Delete reminder")
async def delete_reminder_endpoint(reminder_id: int, _auth: None = Depends(require_auth)):
    await db.delete_reminder(reminder_id)
    return {"success": True}


@app.get("/api/reminders/due", summary="Get reminders due soon")
async def due_reminders(within_days: int = 3, _auth: None = Depends(require_auth)):
    reminders = await db.get_due_reminders(within_days)
    return {"reminders": reminders, "count": len(reminders)}


# ── Tax-ready Reports ────────────────────────────────────────

@app.get("/api/tax/summary", summary="Annual tax summary")
async def tax_summary(year: int = None, _auth: None = Depends(require_auth)):
    if not year:
        year = datetime.utcnow().year
    summary = await db.get_tax_summary(year)
    return summary


@app.get("/api/tax/transactions", summary="List transactions by tax tag")
async def tax_transactions(year: int = None, tag: str = None,
                           _auth: None = Depends(require_auth)):
    if not year:
        year = datetime.utcnow().year
    txs = await db.get_tagged_transactions(year, tag)
    return {"transactions": txs}


@app.post("/api/tax/tag", summary="Tag a transaction for tax purposes")
async def tag_transaction_endpoint(transaction_id: int, tag: TaxTag, notes: str = "",
                                    _auth: None = Depends(require_auth)):
    await db.tag_transaction(transaction_id, tag, notes)
    return {"success": True}


@app.delete("/api/tax/tag/{transaction_id}", summary="Remove tax tag")
async def untag_transaction_endpoint(transaction_id: int,
                                      _auth: None = Depends(require_auth)):
    await db.untag_transaction(transaction_id)
    return {"success": True}


@app.post("/api/tax/auto-tag", summary="Auto-tag transactions by category")
async def auto_tag_endpoint(year: int = None, _auth: None = Depends(require_auth)):
    if not year:
        year = datetime.utcnow().year
    count = await db.auto_tag_transactions(year, config.TAX_CATEGORY_DEFAULTS)
    return {"success": True, "tagged": count}


@app.get("/api/tax/export", summary="Export tax summary as CSV")
async def tax_export_csv(year: int = None, _auth: None = Depends(require_auth)):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    if not year:
        year = datetime.utcnow().year
    txs = await db.get_tagged_transactions(year)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Description", "Account", "Category", "Amount", "Type", "Tax Tag", "Notes"])
    for tx in txs:
        writer.writerow(_safe_cells([
            tx.get("date", ""), tx.get("description", ""),
            tx.get("account_name", ""), tx.get("category_name", ""),
            tx.get("amount", 0), tx.get("type", ""),
            tx.get("tag") or "untagged", tx.get("notes", ""),
        ]))
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=tax-report-{year}.csv"},
    )


# ── Transaction Search ───────────────────────────────────────

@app.get("/api/transactions/search", summary="Search transactions with filters")
async def search_transactions_endpoint(q: str = "", from_date: str = None, to_date: str = None,
                                        min_amount: float = None, max_amount: float = None,
                                        account_id: int = None, category_id: int = None,
                                        limit: int = 50, offset: int = 0,
                                        _auth: None = Depends(require_auth)):
    txs = await db.search_transactions(q, from_date, to_date, min_amount, max_amount,
                                        account_id, category_id, limit, offset)
    return {"transactions": txs, "count": len(txs)}


# ── Bank CSV Import ──────────────────────────────────────────

@app.get("/api/csv/profiles", summary="List saved CSV import profiles")
async def list_csv_profiles(_auth: None = Depends(require_auth)):
    profiles = await db.get_csv_profiles()
    return {"profiles": profiles}


@app.post("/api/csv/profiles", summary="Save a CSV import profile")
async def create_csv_profile_endpoint(name: str, delimiter: str = ",",
                                       date_col: int = 0, desc_col: int = 1,
                                       amount_col: int = 2, has_header: int = 1,
                                       date_format: str = "YYYY-MM-DD",
                                       amount_positive: str = "positive",
                                       _auth: None = Depends(require_auth)):
    if len(delimiter) != 1:
        raise HTTPException(400, "Delimiter must be a single character")
    pid = await db.create_csv_profile(name, delimiter, date_col, desc_col,
                                       amount_col, has_header, date_format, amount_positive)
    return {"id": pid}


@app.delete("/api/csv/profiles/{profile_id}", summary="Delete a CSV profile")
async def delete_csv_profile_endpoint(profile_id: int, _auth: None = Depends(require_auth)):
    await db.delete_csv_profile(profile_id)
    return {"success": True}


_MAX_CSV_BYTES = 10 * 1024 * 1024
_CSV_DATE_FORMATS = {
    "YYYY-MM-DD": ("%Y-%m-%d",),
    "MM/DD/YYYY": ("%m/%d/%Y", "%m/%d/%y"),
    "DD/MM/YYYY": ("%d/%m/%Y", "%d/%m/%y"),
}
_THOUSANDS = re.compile(r"^\D*\d{1,3}(,\d{3})+(\.\d+)?$")


async def _csv_form(request: Request):
    """Read the form here: FastAPI's own parsing caps each field at 1 MB."""
    form = await request.form(max_part_size=_MAX_CSV_BYTES)
    text = form.get("csv_text")
    if isinstance(text, str):
        text = text.removeprefix("\ufeff")  # Excel's byte order mark
    if not isinstance(text, str) or not text:
        raise HTTPException(422, "csv_text is required")
    delimiter = form.get("delimiter") or ","
    if len(delimiter) != 1 or delimiter in '\r\n"':
        raise HTTPException(400, "Delimiter must be a single character")
    return form, text, delimiter


def _form_int(form, key: str, default=None):
    value = form.get(key)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"{key} must be a whole number")


def _csv_rows(text: str, delimiter: str) -> list[list[str]]:
    import csv
    import io
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        return [row for row in reader if row]  # blank lines parse as empty rows
    except csv.Error as e:
        raise HTTPException(400, f"Could not parse CSV: {e}")


def _csv_date(value: str, date_format: str) -> str:
    for fmt in _CSV_DATE_FORMATS[date_format]:
        try:
            return datetime.strptime(value.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"not a {date_format} date")


def _csv_amount(value: str) -> float:
    text = value.strip().replace("$", "").strip()
    # A comma anywhere else is likely a decimal comma: don't guess.
    if "," in text and not _THOUSANDS.match(text):
        raise ValueError("ambiguous comma in amount")
    amount = float(text.replace(",", ""))
    if not math.isfinite(amount):
        raise ValueError("amount is not a finite number")
    return amount


def _is_header(row: list[str], date_col: int, amount_col: int, date_format: str) -> bool:
    """A header row has neither a readable date nor a readable amount."""
    for col, parse in ((date_col, lambda v: _csv_date(v, date_format)),
                       (amount_col, _csv_amount)):
        if col < len(row):
            try:
                parse(row[col])
                return False
            except ValueError:
                pass
    return True


@app.post("/api/csv/preview", summary="Parse CSV and preview first rows")
async def csv_preview(request: Request, _auth: None = Depends(require_auth)):
    _, csv_text, delimiter = await _csv_form(request)
    rows = _csv_rows(csv_text, delimiter)
    return {"headers": rows[0] if rows else [], "preview": rows[1:6],
            "total_rows": csv_text.strip().count("\n") + 1}


@app.post("/api/csv/import", summary="Import CSV transactions")
async def csv_import(request: Request, _auth: None = Depends(require_auth)):
    form, csv_text, delimiter = await _csv_form(request)
    date_col = _form_int(form, "date_col", 0)
    desc_col = _form_int(form, "desc_col", 1)
    amount_col = _form_int(form, "amount_col", 2)
    account_id = _form_int(form, "account_id")
    category_id = _form_int(form, "category_id")
    date_format = form.get("date_format") or "YYYY-MM-DD"
    amount_positive = form.get("amount_positive") or "positive"
    profile_name = form.get("profile_name")
    if date_format not in _CSV_DATE_FORMATS:
        raise HTTPException(400, "Unknown date format")
    if min(date_col, desc_col, amount_col) < 0:
        raise HTTPException(422, "Column numbers cannot be negative")

    rows = _csv_rows(csv_text, delimiter)
    if not rows:
        return {"success": False, "message": "Empty CSV"}

    # Get default account if not specified
    accounts = await db.get_accounts()
    if not account_id:
        account_id = accounts[0]["id"] if accounts else None
        if not account_id:
            return {"success": False, "message": "No account specified and no accounts exist"}
    elif account_id not in {a["id"] for a in accounts}:
        raise HTTPException(404, "Account not found")

    # Save profile if requested
    if profile_name:
        await db.create_csv_profile(profile_name, delimiter, date_col, desc_col,
                                     amount_col, 1, date_format, amount_positive)

    if _is_header(rows[0], date_col, amount_col, date_format):
        rows = rows[1:]

    parsed = []
    skipped = 0
    for row in rows:
        try:
            date_str = _csv_date(row[date_col], date_format)
            desc = row[desc_col].strip() if desc_col < len(row) else ""
            amount = _csv_amount(row[amount_col])
        except (ValueError, IndexError):
            skipped += 1
            continue
        if amount_positive == "absolute":
            # Unsigned exports: every row is treated as money going out.
            amount = -abs(amount)
        parsed.append((date_str, desc, amount, "income" if amount > 0 else "expense"))

    await db.import_transactions(account_id, category_id, parsed)
    return {"success": True, "imported": len(parsed), "skipped": skipped}


# ── Updated Dashboard with monthly trend ─────────────────────

@app.get("/api/dashboard", summary="Dashboard data")
async def get_dashboard(_auth: None = Depends(require_auth)):
    now = datetime.utcnow()
    year, month = now.year, now.month

    accounts = await db.get_accounts()
    for acc in accounts:
        acc["balance"] = await db.get_account_balance(acc["id"])

    summary = await db.get_monthly_summary(year, month)
    breakdown = await db.get_category_breakdown(year, month)
    recent = await db.get_transactions(limit=10)

    total_expenses = summary["expenses"] or 1
    for item in breakdown:
        item["pct"] = round((item["total"] / total_expenses) * 100, 1)

    # Monthly trend (last 6 months)
    monthly_trend = []
    for i in range(5, -1, -1):
        m = month - i
        y = year
        while m <= 0:
            m += 12
            y -= 1
        ms = await db.get_monthly_summary(y, m)
        monthly_trend.append({
            "month": f"{y}-{m:02d}",
            "label": datetime(y, m, 1).strftime("%b"),
            "income": ms["income"],
            "expenses": ms["expenses"],
        })

    # Budget status
    budget_status = await db.get_budget_status(year, month)

    return {
        "accounts": accounts,
        "summary": {
            "total_income": summary["income"],
            "total_expenses": summary["expenses"],
            "net": summary["net"],
            "period": f"{now.strftime('%B %Y')}",
        },
        "by_category": breakdown,
        "recent_transactions": recent,
        "monthly_trend": monthly_trend,
        "budgets": budget_status,
        "reminders": await db.get_reminders(),
    }


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    # Served from the root: under /static/ it could never control the page.
    return FileResponse("static/sw.js", media_type="application/javascript")


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    html_path = Path("static/index.html")
    if html_path.exists():
        return HTMLResponse(html_path.read_text())
    return HTMLResponse("<h1>Pacioli</h1><p>Place static/index.html</p>")
