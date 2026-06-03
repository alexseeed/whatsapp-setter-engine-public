"""Critical business rule tests - MUST pass before every deploy."""
from pathlib import Path
import re
import subprocess

from whatsapp_setter_engine.api.dashboard import DASHBOARD_HTML


class TestDashboardJS:
    """Dashboard JavaScript must have no syntax errors or duplicates."""

    def _get_js(self):
        return Path("src/whatsapp_setter_engine/api/dashboard_live_wiring.js").read_text()

    def _get_html(self):
        return DASHBOARD_HTML

    def test_js_syntax_valid(self, tmp_path):
        js = self._get_js()
        js_file = tmp_path / "dashboard.js"
        js_file.write_text(js)
        result = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert result.returncode == 0, f"JS syntax error: {result.stderr}"

    def test_no_duplicate_functions(self):
        js = self._get_js()
        funcs = re.findall(r"^\s{2}(?:async )?function\s+(\w+)", js, re.MULTILINE)
        dupes = {f: funcs.count(f) for f in set(funcs) if funcs.count(f) > 1}
        assert not dupes, f"Duplicate JS functions: {dupes}"

    def test_no_duplicate_let_const(self):
        js = self._get_js()
        decls = re.findall(r"^\s{2}(let|const)\s+(\w+)", js, re.MULTILINE)
        seen = {}
        for kind, name in decls:
            seen[name] = seen.get(name, 0) + 1
        dupes = {k: v for k, v in seen.items() if v > 1}
        assert not dupes, f"Duplicate let/const declarations: {dupes}"

    def test_no_duplicate_html_ids(self):
        html = self._get_html().split("<script>", 1)[0]
        ids = re.findall(r'id="([^"]+)"', html)
        dupes = {i: ids.count(i) for i in set(ids) if ids.count(i) > 1}
        assert not dupes, f"Duplicate HTML IDs: {dupes}"


    def test_no_escaped_quotes_in_js_strings(self):
        """Escaped quotes (\' or \") in Python f-strings become literal quotes in JS and break it."""
        content = Path("src/whatsapp_setter_engine/api/dashboard.py").read_text() + "\n" + self._get_js()
        # In the Python source, look for patterns like: =' + or =\' + inside JS string concatenation
        # These indicate escaped quotes that will break in the rendered JS
        import re
        # Find JS string concatenation with escaped quotes for HTML attributes
        bad_patterns = re.findall(r"=\\['\"].*?\+.*?\\['\"]", content)
        # Filter to only those inside the HTML return strings (not in Python comments)
        real_bad = [p for p in bad_patterns if "onclick" in p or "data-" in p]
        assert not real_bad, f"Escaped quotes in JS HTML attributes will break rendering: {real_bad[:3]}"

    def test_done_chats_use_same_filters_as_active_chats(self):
        js = self._get_js()
        assert "function chatMatchesCurrentFilter(chat)" in js, \
            "Dashboard needs one shared filter predicate for active and done chats"
        assert "function filteredDoneChats()" in js, \
            "Done chats need their own filtered collection"
        assert "const doneChats = filteredDoneChats();" in js, \
            "Done chats must respect the same filter state as active chats"

    def test_pending_message_actions_scope_to_clicked_editor(self):
        js = self._get_js()
        assert 'data-pending-id="${pending.id}"' in js, "Pending message editors must carry scoped message ids"
        assert 'data-pending-action="send"' in js, "Pending actions must be bound via scoped data attributes"
        assert 'const pending = pendingButton.closest("[data-pending-id]");' in js, \
            "Pending actions must resolve the clicked editor locally"
        assert 'onclick="' not in js, "Pending actions must use event delegation, not inline onclick handlers"

    def test_analytics_tab_is_wired_end_to_end(self):
        html = self._get_html()
        js = self._get_js()
        assert 'data-page="analytics"' in html, "Analytics nav item missing from dashboard"
        assert 'id="page-analytics"' in html, "Analytics page missing from dashboard"
        assert 'data-analytics-window="30d"' in html, "Analytics window switch missing"
        assert '/api/analytics?window=${encodeURIComponent(state.analyticsWindow || "30d")}' in js, \
            "Dashboard must fetch analytics data from the API"
        assert 'function renderAnalytics()' in js, "Analytics renderer missing from live wiring"

    def test_send_now_handles_api_errors_honestly(self):
        js = self._get_js()
        assert "if (!response.ok)" in js, "fetchJson must reject failed API responses"
        assert 'fetchJson(`/api/queue/${queueId}/send-now`, { method: "POST" })' in js, \
            "Send-now must call the queue send endpoint"
        assert 'toast(error.message || "Queue-Aktion fehlgeschlagen", "error");' in js or \
            'toast(error.message || "Aktion fehlgeschlagen", "error");' in js, \
            "Send errors must surface honestly in the UI"


class TestFollowUpRules:
    """No follow-ups if lead never replied to opener."""

    def test_no_followup_without_reply_in_code(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        # The rule must exist: skip if touchpoints > 0 and no inbound
        assert "no_reply_to_opener" in code, "Missing no_reply_to_opener skip rule in orchestrator"
        assert "touchpoints_count > 0" in code and "last_inbound_at" in code, \
            "Follow-up rule must check touchpoints AND last_inbound_at"

    def test_no_followup_rule_is_strict(self):
        """The rule must NOT allow any follow-ups (no >= 3 or >= 2 threshold)."""
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        # Find the no_reply block
        idx = code.find("no_reply_to_opener")
        assert idx > 0
        # The block before it should NOT have "touchpoints_count >= 3" or similar threshold
        block = code[max(0, idx - 300):idx]
        assert "touchpoints_count >= 3" not in block, "Follow-up rule allows too many touchpoints"
        assert "touchpoints_count >= 2" not in block, "Follow-up rule allows too many touchpoints"


class TestBestandskundeExclusion:
    """Bestandskunden must never be contacted."""

    def test_upsert_checks_bestandskunde(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        assert "Bestandskunde" in code, "Bestandskunde check missing from orchestrator"

    def test_outbound_skips_bestandskunde(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        # Must be in run_outbound
        outbound_start = code.find("async def run_outbound")
        outbound_code = code[outbound_start:outbound_start + 5000]
        assert "Bestandskunde" in outbound_code, "run_outbound must check for Bestandskunde status"


class TestBookingSafetyNet:
    """Bot must never send fake booking confirmations."""

    def test_safety_net_exists(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        assert "BOOKING_SAFETY_NET" in code or "fake_booking_phrases" in code, \
            "Booking safety net missing - bot could send fake booking text"

    def test_safety_net_checks_common_phrases(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        for phrase in ["einladung kommt", "einladung geht", "ist gebucht"]:
            assert phrase in code, f"Safety net missing phrase: {phrase}"


class TestAutoReplyDetection:
    """Auto-responder messages must be detected and ignored."""

    def test_auto_responder_detection_exists(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        assert "_is_auto_responder" in code, "Auto-responder detection missing"
        assert "ignored_auto_responder" in code, "Auto-responder must return ignored status"


class TestStopDetection:
    """Stop signals must be respected."""

    def test_stop_detection_exists(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        assert "_is_stop" in code, "Stop detection missing"
        assert "stopped" in code, "Must set stopped=True on stop signal"


class TestDailyLimitsIncludeManual:
    """Manual Timelines sends must count toward daily limits."""

    def test_outbound_counts_manual_sends(self):
        with open("src/whatsapp_setter_engine/services/orchestrator.py") as f:
            code = f.read()
        assert "manual_timelines" in code, "Manual sends must be tracked"
        outbound_start = code.find("async def run_outbound")
        outbound_code = code[outbound_start:outbound_start + 3000]
        assert "manual" in outbound_code.lower(), "run_outbound must count manual sends toward limits"


class TestVoiceTranscription:
    """Voice messages must be transcribed."""

    def test_voice_extraction_handles_timelines_format(self):
        with open("src/whatsapp_setter_engine/main.py") as f:
            code = f.read()
        assert "temporary_download_url" in code, "Must handle Timelines temporary_download_url"
        assert "attachment_url" in code, "Must handle Timelines attachment_url"

    def test_mime_type_fix(self):
        with open("src/whatsapp_setter_engine/main.py") as f:
            code = f.read()
        assert "binary/octet-stream" in code, "Must fix binary/octet-stream MIME type for audio"


class TestEnvSafety:
    """Database URL must be absolute path."""

    def test_database_url_is_absolute(self):
        with open("src/whatsapp_setter_engine/config.py") as f:
            code = f.read()
        assert "sqlite:////data/" in code, "DATABASE_URL default must use an absolute /data path"


class TestDeploySafety:
    """Deploy script must block stale or unsafe deploys."""

    def test_deploy_runs_full_quality_gate(self):
        with open("deploy.sh") as f:
            code = f.read()
        assert 'LOCAL_PYTEST="$ROOT_DIR/.venv/bin/pytest"' in code, "deploy.sh must use the repo venv pytest"
        assert '"$LOCAL_PYTEST" -q' in code, "deploy.sh must run the full pytest suite"
        assert '"$LOCAL_RUFF" check' in code, "deploy.sh must run ruff before deploy"

    def test_deploy_checks_server_git_state(self):
        with open("deploy.sh") as f:
            code = f.read()
        assert "git fetch \"$SERVER_GIT_URL\"" in code, "deploy.sh must fetch server git history"
        assert "git merge-base --is-ancestor" in code, "deploy.sh must block if server is newer than local"
        assert "Server worktree is dirty - deploy blocked" in code, "deploy.sh must block on dirty server state"


class TestSnoozeFeature:
    """Auto-snooze for long-term follow-ups."""

    def test_snooze_fields_in_schema(self):
        with open("src/whatsapp_setter_engine/schemas.py") as f:
            code = f.read()
        assert "snooze_until" in code, "snooze_until field missing from schemas"
        assert "snooze_reason" in code, "snooze_reason field missing from schemas"
