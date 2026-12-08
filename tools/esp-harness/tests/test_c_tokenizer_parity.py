"""Real C-vs-Python parity tests for console_tokenize.h and console_log_buffer.h.

Compiles the actual C headers from components/esp-harness-console/include/harness/
with a host C compiler (gcc/clang/cc) and compares every test vector 1:1 against
esp_harness.core.parser.tokenise_console_line_checked().
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from esp_harness.core.parser import tokenise_console_line_checked

MONOREPO_ROOT = Path(__file__).resolve().parents[3]
CONSOLE_INC = MONOREPO_ROOT / "components" / "esp-harness-console" / "include"

_HARNESS_C = r"""
#include <stdio.h>
#include <string.h>
#include "harness/console_tokenize.h"
#include "harness/console_log_buffer.h"

static void print_json_str(const char *s) {
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        if (*p == '"' || *p == '\\') {
            putchar('\\');
            putchar(*p);
        } else if (*p == '\n') {
            fputs("\\n", stdout);
        } else if (*p == '\r') {
            fputs("\\r", stdout);
        } else if (*p == '\t') {
            fputs("\\t", stdout);
        } else {
            putchar(*p);
        }
    }
    putchar('"');
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--test-log-buf") == 0) {
        console_log_buffer_t b;
        memset(&b, 0, sizeof(b));
        char out[CONSOLE_LOG_BYTES];
        /* Push capacity + 2 messages to trigger overflow drop */
        for (int i = 0; i < CONSOLE_LOG_CAPACITY + 2; ++i) {
            char msg[32];
            int n = snprintf(msg, sizeof(msg), "msg_%d\n", i);
            console_log_push(&b, msg, n);
        }
        if (b.dropped != 2) return 10;
        /* While replying=true, pop must return false */
        b.replying = true;
        if (console_log_pop(&b, out)) return 11;
        b.replying = false;
        /* Drain all queued messages in FIFO order */
        int popped = 0;
        while (console_log_pop(&b, out)) {
            char expected[32];
            snprintf(expected, sizeof(expected), "msg_%d\n", popped);
            if (strcmp(out, expected) != 0) return 12;
            popped++;
        }
        if (popped != CONSOLE_LOG_CAPACITY) return 13;
        /* Negative formatted increments format_errors */
        console_log_push(&b, "", -1);
        if (b.format_errors != 1) return 14;
        /* Oversize formatted increments truncated */
        char big[CONSOLE_LOG_BYTES + 16];
        memset(big, 'x', sizeof(big) - 1);
        big[sizeof(big) - 1] = '\0';
        console_log_push(&b, big, (int)strlen(big));
        if (b.truncated != 1) return 15;
        puts("LOG_BUF_OK");
        return 0;
    }

    char line[2048];
    while (fgets(line, sizeof(line), stdin) != NULL) {
        size_t len = strlen(line);
        if (len > 0 && line[len - 1] == '\n') {
            line[len - 1] = '\0';
        }
        console_args_t args;
        const char *err = console_tokenize(line, &args);
        fputs("{\"argv\":[", stdout);
        for (int i = 0; i < args.argc; ++i) {
            if (i > 0) putchar(',');
            print_json_str(args.argv[i]);
        }
        fputs("],\"err\":", stdout);
        if (err) {
            print_json_str(err);
        } else {
            fputs("null", stdout);
        }
        puts("}");
    }
    return 0;
}
"""

_VECTORS = [
    "",
    "   \t  \r",
    "?ping",
    "?ping\r",
    "  scene   next  ",
    'wifi connect ssid="My Wi-Fi" pass="a b c"',
    'dash snapshot "{\"total\":1,\"msg\":\"$ echo \\\"hi\\\" world\"}"',
    'dash prompt "{\"id\":\"req_1\",\"tool\":\"Bash\",\"cmd\":\"ls -la\"}"',
    'dash usage "{\"pct\":42,\"reset\":\"14:00\"}"',
    "a b c d e f g h",
    "a b c d e f g h i",  # > CONSOLE_MAX_ARGS (8) -> error
    'dash "unterminated',  # unterminated quote -> error
    'wifi ssid="unterminated',  # unterminated legacy quote -> error
    'cmd "" empty',
]


def _find_compiler() -> str | None:
    for cc in ("gcc", "clang", "cc"):
        found = shutil.which(cc)
        if found:
            return found
    return None


@pytest.fixture(scope="module")
def c_harness_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cc = _find_compiler()
    if cc is None:
        pytest.skip("No host C compiler (gcc/clang/cc) found on PATH")
    work = tmp_path_factory.mktemp("c_tok_parity")
    src = work / "parity.c"
    exe = work / ("parity.exe" if Path(cc).suffix.lower() == ".exe" else "parity")
    src.write_text(_HARNESS_C, encoding="utf-8")
    proc = subprocess.run(
        [cc, "-std=c11", "-Wall", "-Wextra", f"-I{CONSOLE_INC}", str(src), "-o", str(exe)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Failed to compile C parity harness:\n{proc.stderr}"
    return exe


def test_c_and_python_tokenizer_match_exact(c_harness_bin: Path):
    stdin_data = "\n".join(_VECTORS) + "\n"
    proc = subprocess.run(
        [str(c_harness_bin)],
        input=stdin_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    c_results = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(c_results) == len(_VECTORS)

    for vec, c_res in zip(_VECTORS, c_results):
        py_argv, py_err = tokenise_console_line_checked(vec)
        assert c_res["argv"] == py_argv, f"argv mismatch on {vec!r}: C={c_res} Py=({py_argv}, {py_err})"
        assert c_res["err"] == py_err, f"err mismatch on {vec!r}: C={c_res} Py=({py_argv}, {py_err})"


def test_c_console_log_buffer(c_harness_bin: Path):
    proc = subprocess.run(
        [str(c_harness_bin), "--test-log-buf"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"log buffer check failed rc={proc.returncode}: {proc.stderr}"
    assert "LOG_BUF_OK" in proc.stdout
