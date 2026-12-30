"""Workspace-scoped Antigravity prompt logger for prompt-log.md.

Runs either as an Antigravity lifecycle hook (reads JSON payload from stdin,
writes valid protojson to stdout) or via CLI `--reset` to clear pre-timer test
logs before starting the assessment window.

Logs clean chat only:
- User prompts (extracted from <USER_REQUEST>...</USER_REQUEST>)
- Interactive ask_question Q&A choices
- Full visible assistant responses (`PLANNER_RESPONSE.content`)
- Local timestamps

Excludes tool-call summaries, raw tool outputs, and internal `thinking`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import traceback
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = WORKSPACE_ROOT / ".agents"
LOG_PATH = WORKSPACE_ROOT / "prompt-log.md"
STATE_PATH = AGENTS_DIR / ".prompt_log_state.json"
ERROR_LOG_PATH = AGENTS_DIR / ".prompt_log_errors.log"


def _norm_path(p: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _is_in_workspace(candidate: str | None) -> bool:
    if not candidate:
        return False
    try:
        root_norm = _norm_path(WORKSPACE_ROOT)
        cand_norm = _norm_path(candidate)
        return os.path.commonpath([root_norm, cand_norm]) == root_norm
    except ValueError:
        # Different drives on Windows, etc.
        return False


def _payload_targets_workspace(payload: dict[str, Any]) -> bool:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and _is_in_workspace(cwd):
        return True
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for wp in ws_paths:
            if isinstance(wp, str) and _is_in_workspace(wp):
                return True
    return False


def _empty_response(event_name: str) -> dict[str, Any]:
    if event_name == "Stop":
        return {"decision": "allow"}
    return {}


def _format_timestamp(iso_ts: str | None = None) -> str:
    if iso_ts:
        try:
            parsed = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z").strip()
        except ValueError:
            pass
    return dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z").strip()


def _extract_user_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
    if m:
        extracted = m.group(1).strip()
    else:
        cleaned = re.sub(
            r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>",
            "",
            text,
            flags=re.DOTALL,
        )
        cleaned = re.sub(
            r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>",
            "",
            cleaned,
            flags=re.DOTALL,
        )
        extracted = cleaned.strip()

    if not extracted:
        return ""
    # Skip internal harness messages such as plan review prompts.
    if extracted.startswith("[plan review"):
        return ""
    return extracted


def _hash_text(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"conversations": {}}


def _save_state(state: dict[str, Any]) -> None:
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp_path, STATE_PATH)


def _resolve_transcript_path(transcript_path: str | None) -> Path | None:
    if not transcript_path:
        return None
    p = Path(transcript_path)
    full = p.parent / "transcript_full.jsonl"
    if full.is_file():
        return full
    if p.is_file():
        return p
    return None


def _parse_transcript(path: Path) -> list[dict[str, Any]]:
    by_step: dict[int, dict[str, Any]] = {}
    fallback_entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                # Tolerate a partially written trailing line during concurrent flush.
                continue
            if not isinstance(obj, dict):
                continue
            si = obj.get("step_index")
            if isinstance(si, int):
                by_step[si] = obj
            else:
                fallback_entries.append(obj)
    ordered = [by_step[k] for k in sorted(by_step.keys())]
    ordered.extend(fallback_entries)
    return ordered


def _decode_questions(args: Any) -> list[dict[str, Any]]:
    if not isinstance(args, dict):
        return []
    raw_q = args.get("questions")
    if isinstance(raw_q, str):
        try:
            raw_q = json.loads(raw_q)
        except json.JSONDecodeError:
            return []
    if isinstance(raw_q, list):
        return [q for q in raw_q if isinstance(q, dict)]
    return []


def _parse_qa_answer(content: str) -> tuple[str | None, dict[int, str]]:
    """Extract optional completion timestamp and {1: answer, ...} mapping."""
    completed_ts: str | None = None
    answers: dict[int, str] = {}
    cur_idx: int | None = None
    cur_lines: list[str] = []

    def _flush() -> None:
        if cur_idx is not None:
            answers[cur_idx] = "\n".join(cur_lines).strip()

    for line in content.replace("\r\n", "\n").splitlines():
        if line.startswith("Completed At:"):
            completed_ts = line.split(":", 1)[1].strip()
            continue
        if line.startswith("Created At:") or line.startswith("Duration:"):
            continue
        m = re.match(r"^A(\d+):\s*(.*)$", line)
        if m:
            _flush()
            cur_idx = int(m.group(1))
            cur_lines = [m.group(2)]
        elif cur_idx is not None:
            cur_lines.append(line)
    _flush()
    return completed_ts, answers


def _is_qa_answer_step(step: dict[str, Any]) -> bool:
    if step.get("type") != "GENERIC" or step.get("status") != "DONE":
        return False
    content = step.get("content")
    if not isinstance(content, str):
        return False
    return bool(re.search(r"^A\d+:", content, re.MULTILINE))


def _ensure_session_header(
    conv_id: str, conv_state: dict[str, Any], buffer: list[str]
) -> None:
    if not buffer and (not LOG_PATH.exists() or LOG_PATH.stat().st_size == 0):
        buffer.append("# Prompt Log\n\n")
    if not conv_state.get("header_written"):
        short_id = conv_id[:8] if conv_id else "unknown"
        ts = _format_timestamp()
        buffer.append(f"## Session ({ts}) — `{short_id}`\n\n")
        conv_state["header_written"] = True


def _append_entries(chunks: list[str]) -> None:
    if not chunks:
        return
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8", newline="\n") as f:
        f.write("".join(chunks))
        f.flush()


def _log_error(err: BaseException) -> None:
    try:
        AGENTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = _format_timestamp()
        with ERROR_LOG_PATH.open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"[{ts}] {type(err).__name__}: {err}\n")
            f.write(traceback.format_exc())
            f.write("\n")
    except OSError:
        pass


def _process_hook(payload: dict[str, Any]) -> dict[str, Any]:
    event_name = str(payload.get("hookEventName") or "")
    if not _payload_targets_workspace(payload):
        return _empty_response(event_name)

    conv_id = str(payload.get("conversationId") or "default")
    state = _load_state()
    conversations = state.setdefault("conversations", {})
    conv_state = conversations.setdefault(
        conv_id,
        {
            "header_written": False,
            "logged_steps": [],
            "pending_user_hashes": [],
            "last_user_hash": "",
        },
    )

    logged_steps: set[int] = {
        int(s) for s in conv_state.get("logged_steps", []) if isinstance(s, int)
    }
    pending_hashes: list[str] = [
        h for h in conv_state.get("pending_user_hashes", []) if isinstance(h, str)
    ]
    last_user_hash: str = str(conv_state.get("last_user_hash") or "")

    chunks: list[str] = []
    transcript_file = _resolve_transcript_path(payload.get("transcriptPath"))

    if transcript_file is not None:
        steps = _parse_transcript(transcript_file)
        step_by_index = {
            s["step_index"]: s for s in steps if isinstance(s.get("step_index"), int)
        }

        for idx, step in enumerate(steps):
            si = step.get("step_index")
            if not isinstance(si, int):
                continue
            step_type = step.get("type")
            status = step.get("status")

            # 1) User prompt
            if step_type == "USER_INPUT" and step.get("source") == "USER_EXPLICIT":
                if si in logged_steps:
                    continue
                content = step.get("content")
                if not isinstance(content, str):
                    continue
                user_text = _extract_user_text(content)
                if not user_text:
                    logged_steps.add(si)
                    continue
                h = _hash_text(user_text)
                if h in pending_hashes:
                    pending_hashes.remove(h)
                    logged_steps.add(si)
                    last_user_hash = h
                    continue
                _ensure_session_header(conv_id, conv_state, chunks)
                ts = _format_timestamp(step.get("created_at"))
                chunks.append(f"### User ({ts})\n\n{user_text}\n\n")
                logged_steps.add(si)
                last_user_hash = h
                continue

            # 2) Assistant visible response & ask_question Q&A
            if step_type == "PLANNER_RESPONSE" and status == "DONE":
                # 2a) Visible assistant text (never log `thinking` or tool calls)
                resp_text = step.get("content")
                if isinstance(resp_text, str) and resp_text.strip() and si not in logged_steps:
                    _ensure_session_header(conv_id, conv_state, chunks)
                    ts = _format_timestamp(step.get("created_at"))
                    chunks.append(f"### Assistant ({ts})\n\n{resp_text.strip()}\n\n")
                    logged_steps.add(si)

                # 2b) Paired ask_question Q&A
                tool_calls = step.get("tool_calls") or []
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if not isinstance(tc, dict) or tc.get("name") != "ask_question":
                            continue
                        questions = _decode_questions(tc.get("args"))
                        if not questions:
                            continue
                        # Find the paired GENERIC answer step (usually si + 1).
                        ans_step = step_by_index.get(si + 1)
                        if not (ans_step and _is_qa_answer_step(ans_step)):
                            ans_step = None
                            for cand in steps[idx + 1 :]:
                                if cand.get("type") == "USER_INPUT":
                                    break
                                if _is_qa_answer_step(cand):
                                    ans_step = cand
                                    break
                        if not ans_step:
                            continue
                        ans_si = ans_step.get("step_index")
                        if not isinstance(ans_si, int) or ans_si in logged_steps:
                            continue
                        completed_ts, answers = _parse_qa_answer(
                            str(ans_step.get("content") or "")
                        )
                        if not answers:
                            continue
                        _ensure_session_header(conv_id, conv_state, chunks)
                        ts = _format_timestamp(completed_ts or ans_step.get("created_at"))
                        lines = [f"### Clarifying Q&A ({ts})\n\n"]
                        for qi, q_obj in enumerate(questions, start=1):
                            q_text = str(q_obj.get("question") or "").strip()
                            a_text = answers.get(qi, "").strip()
                            lines.append(f"**Q{qi}:** {q_text}\n")
                            lines.append(f"**A{qi}:** {a_text}\n\n")
                        chunks.append("".join(lines))
                        logged_steps.add(ans_si)

    # 3) Early user-prompt flush on PreInvocation (invocationNum == 0)
    if event_name == "PreInvocation" and payload.get("invocationNum") == 0:
        last_input = payload.get("lastUserInput")
        if isinstance(last_input, str):
            user_text = _extract_user_text(last_input)
            if user_text:
                h = _hash_text(user_text)
                if h != last_user_hash and h not in pending_hashes:
                    _ensure_session_header(conv_id, conv_state, chunks)
                    ts = _format_timestamp()
                    chunks.append(f"### User ({ts})\n\n{user_text}\n\n")
                    pending_hashes.append(h)
                    last_user_hash = h

    _append_entries(chunks)

    conv_state["logged_steps"] = sorted(logged_steps)
    conv_state["pending_user_hashes"] = pending_hashes
    conv_state["last_user_hash"] = last_user_hash
    _save_state(state)

    return _empty_response(event_name)


def _reset() -> int:
    removed: list[str] = []
    for target in (LOG_PATH, STATE_PATH, ERROR_LOG_PATH):
        if target.exists():
            target.unlink()
            removed.append(str(target.relative_to(WORKSPACE_ROOT)))

    print("Prompt logger reset complete.")
    if removed:
        print("Removed: " + ", ".join(removed))
    else:
        print("Nothing to remove (already clean).")

    git_dir = WORKSPACE_ROOT / ".git"
    if git_dir.exists():
        print("WARNING: .git already exists in workspace — verify commit timestamps!")
    else:
        print("OK: No .git directory exists yet (safe before starting the timer).")

    print("\nReady-to-start checklist:")
    print("  1. Click 'Start Assessment' to begin your 180-minute timer.")
    print("  2. Open a fresh Antigravity conversation in d:\\titan_ai_assessment.")
    print("  3. Run `git init -b main`, create your public GitHub repo, and commit/push within the window.")
    print("  4. Verify `prompt-log.md` is updated and committed before final submission.")
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--reset":
        return _reset()

    event_name = ""
    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event_name = str(payload.get("hookEventName") or "")
        result = _process_hook(payload)
    except Exception as exc:  # Fail open so hooks never break the agent loop.
        _log_error(exc)
        result = _empty_response(event_name)

    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
