# Stub `pi` for tests/test_invoke_endpoints.py, mimicking `pi --mode json ...` as Pi
# 1.11.0 wrote it in a live run: the session header, a user message, an assistant
# message, agent_end with the run's messages, agent_settled. `--session ID` keeps the
# id, `--fork ID` and a fresh run get a new one. The prompt is the argument after `--`;
# with no such argument it is the piped stdin. Pi 1.11.0 trims stdin and glues it to a
# message with no separator, and the stub does the same.
#
# STUB_MODE: (unset) normal | error (the answer ends with stopReason error and an
# errorMessage; the process still exits 0, as Pi does) | retry (a failed agent_end
# with willRetry, then a normal one) | crash (the session header, then $STUB_STDERR on
# stderr and exit 3, with no verdict) | second (a first run that answers "draft", then
# a second agent_start with an empty answer). STUB_ANSWER final text.
# STUB_LOG: append one JSON line per call (argv, env, cwd, stdin text, prompt).
import json
import os
import sys
import uuid

args = sys.argv[1:]
VALUED = {"--mode", "--session", "--fork", "--tools", "--provider", "--model", "--thinking", "-e"}
options: dict[str, str] = {}
prompt = ""
index = 0
while index < len(args):
    arg = args[index]
    if arg == "--":
        prompt = " ".join(args[index + 1 :])
        break
    if arg in VALUED:
        options[arg] = args[index + 1]
        index += 2
    else:
        options[arg] = ""
        index += 1
piped = "" if sys.stdin.isatty() else sys.stdin.read()
session = options.get("--session") or str(uuid.uuid4())
mode = os.environ.get("STUB_MODE", "")
answer = os.environ.get("STUB_ANSWER", "PONG")
log = os.environ.get("STUB_LOG")
if log:
    with open(log, "a") as handle:
        entry = {
            "argv": sys.argv,
            "env": dict(os.environ),
            "cwd": os.getcwd(),
            "stdin": piped,
            "prompt": prompt,
            "thread": session,
        }
        handle.write(json.dumps(entry) + "\n")
if options.get("--mode") != "json":
    print("the stub speaks --mode json only", file=sys.stderr)
    sys.exit(1)


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


def usage() -> dict:
    return {"input": 100, "output": 7, "totalTokens": 107, "cost": {"total": 0.5}}


user = {"role": "user", "content": [{"type": "text", "text": piped.strip() + prompt}]}
failed = {
    "role": "assistant",
    "content": [],
    "usage": usage(),
    "stopReason": "error",
    "errorMessage": "404: model 'orchard-9' not found",
}
done = {
    "role": "assistant",
    "content": [{"type": "thinking", "thinking": "short"}, {"type": "text", "text": answer}],
    "usage": usage(),
    "stopReason": "stop",
}
emit({"type": "session", "version": 3, "id": session, "cwd": os.getcwd()})
if mode == "crash":
    print(os.environ.get("STUB_STDERR", "boom"), file=sys.stderr)
    sys.exit(3)
if mode == "second":
    draft = {**done, "content": [{"type": "text", "text": "draft"}]}
    emit({"type": "agent_start"})
    emit({"type": "message_end", "message": draft})
    emit({"type": "agent_end", "messages": [user, draft], "willRetry": False})
    emit({"type": "agent_start"})
    empty = {**done, "content": []}
    emit({"type": "message_end", "message": empty})
    emit({"type": "agent_end", "messages": [user, empty], "willRetry": False})
    emit({"type": "agent_settled", "aborted": False})
    sys.exit(0)
emit({"type": "agent_start"})
emit({"type": "message_end", "message": user})
if mode == "retry":
    emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "errorMessage": "529"})
    emit({"type": "agent_end", "messages": [user, failed], "willRetry": True})
    emit({"type": "agent_start"})
last = failed if mode == "error" else done
emit(
    {
        "type": "tool_execution_start",
        "toolCallId": "call-1",
        "toolName": "read",
        "args": {"path": "a.py"},
    }
)
emit({"type": "tool_execution_end", "toolCallId": "call-1", "toolName": "read", "isError": False})
emit({"type": "message_end", "message": last})
emit({"type": "agent_end", "messages": [user, last], "willRetry": False})
emit({"type": "agent_settled", "aborted": False})
