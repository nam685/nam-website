import json
import logging
import os
import re
import subprocess
from datetime import timedelta
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import quote

from django.db.models import Sum
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from website.slops_limits import (
    ALLOWED_EXTENSIONS,
    MAX_FILES_PER_TURN,
    MAX_SINGLE_FILE,
    MAX_TOTAL_UPLOAD,
    PREVIEW_MAX_BYTES,
    TEXT_EXTENSIONS,
)
from website.tasks import sudo_mkdir_p, sudo_read_bytes, sudo_rm_rf, sudo_write_file

from ..auth import require_admin, verify_token
from ..models import Attachment, Download, Session, Turn
from ..utils import get_client_ip, parse_json_body, parse_pagination

logger = logging.getLogger(__name__)

_WORKSPACE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_UPLOAD_PATH_RE = re.compile(r"^uploads/\d+(/\d+)?$")


def _safe_basename(filename):
    """Strip any directory components; reject empty, dotfiles, or extensionless names."""
    if not filename:
        raise ValueError("Empty filename")
    # Handle both posix and windows separators.
    base = PurePosixPath(filename).name
    base = PureWindowsPath(base).name
    if not base or base.startswith("."):
        raise ValueError("Invalid filename")
    if "." not in base:
        raise ValueError("Filename must have an extension")
    return base


def _validate_extension(filename):
    """Raise ValueError if the extension is not in the allowlist."""
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Extension {ext} not allowed")


def _upload_dir_rel(session_id, turn_id):
    """Relative upload dir inside the workspace."""
    return f"uploads/{session_id}/{turn_id}"


def _upload_dir_abs(workspace, session_id, turn_id):
    """Absolute upload dir under /home/klaude/workspace/<workspace>/."""
    from website.tasks import WORKSPACE_BASE

    return os.path.join(WORKSPACE_BASE, workspace, _upload_dir_rel(session_id, turn_id))


def _is_admin(request):
    auth = request.headers.get("Authorization", "")
    return auth.startswith("Bearer ") and verify_token(auth[7:])


SUBMIT_COOLDOWN = timedelta(hours=1)
GLOBAL_SUBMIT_LIMIT = 10
MAX_PROMPT_LENGTH = 5000
DEFAULT_LIMIT = 20


def _fmt_size(n: int) -> str:
    """Format a byte count as '512 B', '1.5 KB', or '5.0 MB'."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


_PUBLIC_ERROR_MESSAGE = "This request couldn't be completed. Please try again later."


def _public_error(error: str) -> str:
    """A visitor-safe stand-in for a turn's raw error text.

    Raw errors can contain internal provider details (rate limits, API
    endpoints, stack traces) that shouldn't be exposed to the public —
    admins see the real message via `is_admin=True`.
    """
    return _PUBLIC_ERROR_MESSAGE if error else ""


def _serialize_turn(t, is_admin=False):
    data = {
        "id": t.id,
        "prompt": t.prompt,
        "status": t.status,
        "token_count": t.token_count,
        "tool_calls": t.tool_calls,
        "summary": t.summary,
        "error": t.error if is_admin else _public_error(t.error),
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "approved_at": t.approved_at.isoformat() if t.approved_at else None,
        "started_at": t.started_at.isoformat() if t.started_at else None,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "attachments": [
            {
                "id": a.id,
                "filename": a.filename,
                "size": a.size,
                "previewable": os.path.splitext(a.filename)[1].lower() in TEXT_EXTENSIONS,
            }
            for a in t.attachments.all()
        ],
    }
    data["downloads"] = [
        {"id": d.id, "filename": d.filename, "size": d.size, "oversize": d.oversize} for d in t.downloads.all()
    ]
    if is_admin:
        data["submitter_ip"] = t.submitter_ip
    return data


def _serialize_session(s, turns=None, is_admin=False):
    if turns is None:
        turns = s.turns.all()
    return {
        "id": s.id,
        "workspace": s.workspace,
        "status": s.status,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "turns": [_serialize_turn(t, is_admin=is_admin) for t in turns],
    }


def _update_session_status(session):
    """Set session.status to the latest non-rejected turn's status."""
    latest = session.turns.exclude(status="rejected").order_by("-created_at").first()
    session.status = latest.status if latest else "rejected"
    session.save(update_fields=["status"])


def slops_list(request):
    """GET /api/slops/ — public session list, excludes fully rejected, paginated."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        limit, offset = parse_pagination(request, default_limit=DEFAULT_LIMIT, max_limit=100)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid pagination parameters"}, status=400)

    qs = Session.objects.exclude(status="rejected").prefetch_related("turns__attachments")
    total = qs.count()
    sessions = qs[offset : offset + limit]

    is_admin = _is_admin(request)
    return JsonResponse(
        {
            "sessions": [_serialize_session(s, is_admin=is_admin) for s in sessions],
            "total": total,
        }
    )


def slops_detail(request, session_id):
    """GET /api/slops/<id>/ — single session with turns."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        s = Session.objects.prefetch_related("turns__attachments").get(id=session_id)
    except Session.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    return JsonResponse(_serialize_session(s, is_admin=_is_admin(request)))


@csrf_exempt
def slops_submit(request):
    """POST /api/slops/submit/ — rate-limited 1/hr/IP + 10/hr global.

    Accepts JSON (text-only) or multipart/form-data (with files under key `files`).
    """
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    ip = get_client_ip(request)

    # Rate limiting (skip for admin)
    if not _is_admin(request):
        cutoff = timezone.now() - SUBMIT_COOLDOWN
        if Turn.objects.filter(submitter_ip=ip, created_at__gte=cutoff).exists():
            return JsonResponse({"error": "You've already submitted recently. Try again later."}, status=429)
        if Turn.objects.filter(created_at__gte=cutoff).count() >= GLOBAL_SUBMIT_LIMIT:
            return JsonResponse({"error": "Too many submissions globally. Try again later."}, status=429)

    # Parse prompt/session_id based on content-type.
    is_multipart = (request.content_type or "").startswith("multipart/form-data")
    if is_multipart:
        prompt = (request.POST.get("prompt") or "").strip()
        session_id_raw = request.POST.get("session_id")
        try:
            session_id = int(session_id_raw) if session_id_raw else None
        except ValueError:
            return JsonResponse({"error": "Invalid session_id"}, status=400)
        files = request.FILES.getlist("files")
    else:
        body, err = parse_json_body(request)
        if err:
            return err
        prompt = body.get("prompt", "").strip()
        session_id = body.get("session_id")
        if session_id is not None and (isinstance(session_id, bool) or not isinstance(session_id, int)):
            return JsonResponse({"error": "Invalid session_id"}, status=400)
        files = []

    if not prompt:
        return JsonResponse({"error": "Prompt required"}, status=400)
    if len(prompt) > MAX_PROMPT_LENGTH:
        return JsonResponse({"error": f"Too long (max {MAX_PROMPT_LENGTH} chars)"}, status=400)

    # Validate files before touching the DB.
    if len(files) > MAX_FILES_PER_TURN:
        return JsonResponse({"error": f"Too many files (max {MAX_FILES_PER_TURN})"}, status=400)
    total = 0
    validated = []  # list of (basename, UploadedFile)
    for f in files:
        if f.size > MAX_SINGLE_FILE:
            return JsonResponse(
                {"error": f"File '{f.name}' too large (max {MAX_SINGLE_FILE // (1024 * 1024)} MB)"},
                status=413,
            )
        total += f.size
        if total > MAX_TOTAL_UPLOAD:
            return JsonResponse(
                {"error": f"Total upload size too large (max {MAX_TOTAL_UPLOAD // (1024 * 1024)} MB)"},
                status=413,
            )
        try:
            base = _safe_basename(f.name)
            _validate_extension(base)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)
        validated.append((base, f))

    # Session resolution (unchanged behaviour).
    if session_id is not None:
        try:
            session = Session.objects.get(id=session_id)
        except Session.DoesNotExist:
            return JsonResponse({"error": "Session not found"}, status=404)
        if session.turns.filter(status__in=["pending", "approved", "running"]).exists():
            return JsonResponse({"error": "Session already has an active turn"}, status=409)
    else:
        session = Session.objects.create()

    turn = Turn.objects.create(session=session, prompt=prompt, submitter_ip=ip)

    # Files need a workspace dir to live under. If session.workspace isn't set yet
    # (approval normally assigns it), default to "klaude-playground" here so uploads
    # have a stable home — approval won't override an already-set workspace.
    if files:
        if not session.workspace:
            session.workspace = "klaude-playground"
            session.trace_path = os.path.join("/home/klaude/traces", session.workspace, str(session.id))
            session.save(update_fields=["workspace", "trace_path"])

        dest_dir = _upload_dir_abs(session.workspace, session.id, turn.id)
        try:
            sudo_mkdir_p(dest_dir)
            for base, f in validated:
                sudo_write_file(os.path.join(dest_dir, base), f.read())
                Attachment.objects.create(
                    turn=turn,
                    filename=base,
                    size=f.size,
                    content_type=(f.content_type or "")[:100],
                )
        except Exception:
            logger.exception("slops upload failed (session=%s turn=%s)", session.id, turn.id)
            # Best-effort cleanup: remove dir + turn row.
            rel = _upload_dir_rel(session.id, turn.id)
            if _UPLOAD_PATH_RE.match(rel):
                try:
                    sudo_rm_rf(dest_dir)
                except Exception:
                    pass
            turn.delete()
            return JsonResponse({"error": "Failed to save uploads"}, status=500)

    _update_session_status(session)
    return JsonResponse(_serialize_session(session), status=201)


@csrf_exempt
@require_admin
def slops_approve(request, turn_id):
    """POST /api/slops/turns/<turn_id>/approve/ — admin, approve + queue Celery task."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        turn = Turn.objects.select_related("session").get(id=turn_id)
    except Turn.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if turn.status != "pending":
        return JsonResponse({"error": f"Cannot approve turn with status '{turn.status}'"}, status=409)

    session = turn.session

    # Set workspace on first turn approval
    is_first_turn = not session.turns.filter(status="done").exists()
    if is_first_turn:
        workspace = None
        if request.body and request.content_type == "application/json":
            body, err = parse_json_body(request)
            if err:
                return err
            workspace = body.get("workspace")

        if not workspace:
            workspace = "klaude-playground"
        elif not _WORKSPACE_RE.match(workspace):
            return JsonResponse(
                {"error": "Invalid workspace name (alphanumeric, dots, hyphens, underscores)"}, status=400
            )

        session.workspace = workspace
        session.trace_path = os.path.join("/home/klaude/traces", workspace, str(session.id))
        session.save(update_fields=["workspace", "trace_path"])

    turn.status = "approved"
    turn.approved_at = timezone.now()
    turn.save()

    _update_session_status(session)

    # Queue Celery task
    from website.tasks import run_turn

    run_turn.delay(turn.id)

    return JsonResponse(_serialize_session(session, is_admin=True))


def _cleanup_uploads(workspace, session_id, turn_id=None):
    """rm -rf the per-turn or per-session upload dir. No-op if workspace unset.

    Path is built from validated regex inputs; final path is verified to stay
    within the workspace root before shelling out.
    """
    if not workspace:
        return
    rel = _upload_dir_rel(session_id, turn_id) if turn_id is not None else f"uploads/{session_id}"
    if not _UPLOAD_PATH_RE.match(rel):
        return

    from website.tasks import WORKSPACE_BASE

    abs_path = os.path.join(WORKSPACE_BASE, workspace, rel)
    # Defensive: ensure resolved path stays under the workspace root.
    workspace_root = os.path.realpath(os.path.join(WORKSPACE_BASE, workspace))
    if not os.path.realpath(os.path.dirname(abs_path)).startswith(workspace_root):
        return
    try:
        sudo_rm_rf(abs_path)
    except Exception:
        pass


@csrf_exempt
@require_admin
def slops_reject(request, turn_id):
    """POST /api/slops/turns/<turn_id>/reject/ — admin."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        turn = Turn.objects.select_related("session").get(id=turn_id)
    except Turn.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if turn.status != "pending":
        return JsonResponse({"error": f"Cannot reject turn with status '{turn.status}'"}, status=409)

    turn.status = "rejected"
    turn.save()

    _cleanup_uploads(turn.session.workspace, turn.session.id, turn.id)

    _update_session_status(turn.session)

    return JsonResponse(_serialize_session(turn.session, is_admin=True))


@csrf_exempt
@require_admin
def slops_delete(request, session_id):
    """POST /api/slops/<session_id>/delete/ — admin, delete session and all turns."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        session = Session.objects.get(id=session_id)
    except Session.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    workspace = session.workspace
    session_id_copy = session.id
    session.delete()
    _cleanup_uploads(workspace, session_id_copy, None)
    _cleanup_downloads(workspace, session_id_copy)
    return JsonResponse({"ok": True})


@csrf_exempt
@require_admin
def slops_cancel(request, turn_id):
    """POST /api/slops/turns/<turn_id>/cancel/ — admin, cancel a running turn."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        turn = Turn.objects.select_related("session").get(id=turn_id)
    except Turn.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if turn.status not in ("running", "approved"):
        return JsonResponse({"error": f"Cannot cancel turn with status '{turn.status}'"}, status=409)

    # Kill any running klaude process for this session's trace dir
    if turn.session.trace_path:
        trace = turn.session.trace_path
        # Validate trace_path matches expected format before passing to pkill
        if re.fullmatch(r"/home/klaude/traces/[a-zA-Z0-9._-]+/\d+", trace):
            subprocess.run(
                ["sudo", "-u", "klaude", "pkill", "-f", f"--session-dir {trace}"],
                capture_output=True,
            )

    turn.status = "failed"
    turn.error = "Cancelled by admin"
    turn.completed_at = timezone.now()
    turn.save()

    _update_session_status(turn.session)

    return JsonResponse(_serialize_session(turn.session, is_admin=True))


def _atif_to_messages(atif, redact_texts=None):
    """Convert ATIF steps to OpenAI chat message format for TraceViewer.

    `redact_texts` is a set of raw turn-error strings to swap out for the
    public error message — klaude writes its raw failure text (which can
    contain internal provider details) into the trace as a normal agent
    step right before raising, so it leaks here too if not sanitized,
    independently of the turn-level `error` field handled in
    `_serialize_turn`.
    """
    redact_texts = redact_texts or set()
    messages = []
    for step in atif.get("steps", []):
        source = step.get("source")
        if source == "user":
            messages.append({"role": "user", "content": step.get("message", "")})
        elif source == "agent":
            content = step.get("message")
            if content in redact_texts:
                content = _PUBLIC_ERROR_MESSAGE
            msg = {"role": "assistant", "content": content}
            if step.get("tool_calls"):
                msg["tool_calls"] = [
                    {
                        "id": tc.get("tool_call_id", ""),
                        "type": "function",
                        "function": {
                            "name": tc.get("function_name", ""),
                            "arguments": json.dumps(tc["arguments"])
                            if isinstance(tc.get("arguments"), dict)
                            else tc.get("arguments", "{}"),
                        },
                    }
                    for tc in step["tool_calls"]
                ]
            messages.append(msg)
        elif source == "system":
            results = step.get("observation", {}).get("results", [])
            for r in results:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": r.get("tool_call_id", ""),
                        "content": r.get("content", ""),
                    }
                )
    return messages


def slops_trace(request, session_id):
    """GET /api/slops/<id>/trace/ — return ATIF trace with messages for TraceViewer."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        s = Session.objects.get(id=session_id)
    except Session.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if not s.trace_path:
        return JsonResponse({"trace": None})

    from website.tasks import _read_atif_trace

    atif = _read_atif_trace(s.trace_path)
    if not atif:
        return JsonResponse({"trace": None})

    redact_texts = set() if _is_admin(request) else {t.error for t in s.turns.all() if t.error}

    return JsonResponse(
        {
            "trace": {
                "messages": _atif_to_messages(atif, redact_texts=redact_texts),
                "step_count": len(atif.get("steps", [])),
            }
        }
    )


@require_admin
def slops_trace_download(request, session_id):
    """GET /api/slops/<id>/trace/download/ — download raw ATIF JSON file (admin only).

    Header auth only: the frontend fetches it and saves a blob, so the 7-day admin token never
    ends up in a URL (access logs, browser history, Referer).
    """
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        s = Session.objects.get(id=session_id)
    except Session.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if not s.trace_path:
        return JsonResponse({"error": "No trace available"}, status=404)

    from website.tasks import _read_atif_trace

    atif = _read_atif_trace(s.trace_path)
    if not atif:
        return JsonResponse({"error": "No trace available"}, status=404)

    content = json.dumps(atif, indent=2)
    response = HttpResponse(content, content_type="application/json")
    response["Content-Disposition"] = f'attachment; filename="atif-session-{session_id}.json"'
    return response


def slops_stats(request):
    """GET /api/slops/stats/ — aggregate stats from turns."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    completed_turns = Turn.objects.filter(status__in=["done", "failed"])
    total_turns = completed_turns.count()
    completed_sessions = Session.objects.filter(status__in=["done", "failed"]).count()

    agg = completed_turns.aggregate(
        total_tokens=Sum("token_count"),
        total_tool_calls=Sum("tool_calls"),
    )

    done_turns = completed_turns.filter(status="done").count()
    success_rate = round((done_turns / total_turns) * 100, 1) if total_turns > 0 else 0.0

    return JsonResponse(
        {
            "total_sessions": completed_sessions,
            "total_turns": total_turns,
            "total_tokens": agg["total_tokens"] or 0,
            "total_tool_calls": agg["total_tool_calls"] or 0,
            "success_rate": success_rate,
        }
    )


@require_admin
def slops_attachment_preview(request, attachment_id):
    """GET /api/slops/attachments/<id>/preview/ — admin-only text preview."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        a = Attachment.objects.select_related("turn__session").get(id=attachment_id)
    except Attachment.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    ext = os.path.splitext(a.filename)[1].lower()
    if ext not in TEXT_EXTENSIONS:
        return JsonResponse({"error": "Not previewable"}, status=404)

    session = a.turn.session
    if not session.workspace:
        return JsonResponse({"error": "No workspace"}, status=404)

    rel = _upload_dir_rel(session.id, a.turn_id)
    if not _UPLOAD_PATH_RE.match(rel):
        return JsonResponse({"error": "Invalid path"}, status=500)

    from website.tasks import WORKSPACE_BASE

    abs_path = os.path.join(WORKSPACE_BASE, session.workspace, rel, a.filename)
    raw = sudo_read_bytes(abs_path)
    if raw is None:
        return JsonResponse({"error": "File not found"}, status=404)

    total_size = len(raw)
    truncated = total_size > PREVIEW_MAX_BYTES
    chunk = raw[:PREVIEW_MAX_BYTES]
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return JsonResponse({"error": "Not valid UTF-8 text"}, status=400)

    if truncated:
        text += f"\n[truncated — showing first {PREVIEW_MAX_BYTES // 1024} KB of {total_size // 1024} KB]"

    return JsonResponse({"content": text, "truncated": truncated, "total_size": total_size})


_DOWNLOAD_REL_RE_FULL = re.compile(r"downloads/\d+/\d+/[^/\x00]+")


def _ascii_fallback(name: str) -> str:
    """ASCII-only fallback for Content-Disposition filename=, with quotes and CRLF escaped."""
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "_")
    ascii_name = ascii_name.replace("\r", "_").replace("\n", "_")
    return ascii_name or "download"


def _cleanup_downloads(workspace, session_id):
    """rm -rf the per-session downloads dir. No-op if workspace unset."""
    if not workspace:
        return
    rel = f"downloads/{session_id}"
    if not re.fullmatch(r"downloads/\d+", rel):
        return
    from website.tasks import WORKSPACE_BASE

    abs_dir = os.path.join(WORKSPACE_BASE, workspace, rel)
    workspace_root = os.path.realpath(os.path.join(WORKSPACE_BASE, workspace))
    if not os.path.realpath(os.path.dirname(abs_dir)).startswith(workspace_root):
        return
    try:
        sudo_rm_rf(abs_dir)
    except Exception:
        pass


def slops_download(request, download_id):
    """GET /api/slops/downloads/<id>/ — public, streams the file bytes."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    try:
        d = Download.objects.select_related("turn__session").get(id=download_id)
    except Download.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if d.oversize:
        return JsonResponse({"error": "File too large to download"}, status=403)

    session = d.turn.session
    rel = f"downloads/{session.id}/{d.turn.id}/{d.filename}"
    if not _DOWNLOAD_REL_RE_FULL.fullmatch(rel):
        return JsonResponse({"error": "Invalid download"}, status=400)

    from website.tasks import WORKSPACE_BASE

    abs_path = os.path.join(WORKSPACE_BASE, session.workspace, rel)
    real_path = os.path.realpath(abs_path)
    expected_prefix = os.path.realpath(os.path.join(WORKSPACE_BASE, session.workspace, "downloads")) + os.sep
    if not real_path.startswith(expected_prefix):
        return JsonResponse({"error": "Invalid download"}, status=400)

    proc = subprocess.Popen(
        ["sudo", "-u", "klaude", "cat", real_path],
        stdout=subprocess.PIPE,
    )

    def _stream():
        try:
            if proc.stdout is not None:
                yield from iter(lambda: proc.stdout.read(65536), b"")
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    response = StreamingHttpResponse(_stream(), content_type="application/octet-stream")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_ascii_fallback(d.filename)}\"; filename*=UTF-8''{quote(d.filename)}"
    )
    response["Content-Length"] = str(d.size)
    return response
