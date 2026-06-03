"""Sandbox for simulating conversations without sending real messages."""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..api.deps import get_orchestrator
from ..schemas import MessageContext
from ..services.orchestrator import SetterOrchestrator
from ..services.policy import review_message_text

router = APIRouter()


class SimMessage(BaseModel):
    role: str  # "lead" or "bot"
    text: str


class SimRequest(BaseModel):
    lead_name: str = "Max"
    lead_niche: str = "Social Media Agentur"
    messages: list[SimMessage] = Field(default_factory=list)


class BatchScenario(BaseModel):
    name: str
    lead_name: str
    lead_niche: str
    messages: list[str]  # Lead messages only -- bot responds between each


SKEPTICAL_SCENARIOS = [
    BatchScenario(
        name="Kein Interesse",
        lead_name="Tim",
        lead_niche="Webdesign Agentur",
        messages=["wer bist du?", "kein interesse", "warum sollte ich?", "hab schon genug kunden"],
    ),
    BatchScenario(
        name="Preis-Einwand",
        lead_name="Sarah",
        lead_niche="Performance Marketing Agentur",
        messages=["was macht ihr?", "klingt ok, was kostet das?", "das ist mir zu teuer", "ne lass mal"],
    ),
    BatchScenario(
        name="Schon Coaching gemacht",
        lead_name="Markus",
        lead_niche="SEO Agentur",
        messages=["hi", "ich hab schon mal ein coaching gemacht, hat nichts gebracht", "warum seid ihr anders?", "hmm ok"],
    ),
    BatchScenario(
        name="Kaltakquise-Skeptiker",
        lead_name="Lisa",
        lead_niche="E-Mail Marketing Agentur",
        messages=["hey", "kaltakquise ist nichts für mich", "ich will nicht telefonieren müssen", "wie funktioniert euer system dann?"],
    ),
    BatchScenario(
        name="Keine Zeit",
        lead_name="Felix",
        lead_niche="Recruiting Agentur",
        messages=["moin", "hab gerade echt keine zeit", "vielleicht später", "was wäre denn der erste schritt?"],
    ),
    BatchScenario(
        name="DIY-Typ",
        lead_name="Jonas",
        lead_niche="Content Agentur",
        messages=["hi melina", "ich mach mein marketing selber", "youtube und chatgpt reichen doch", "was könnt ihr was ich nicht kann?"],
    ),
    BatchScenario(
        name="Bis zum Termin",
        lead_name="Anna",
        lead_niche="Social Recruiting Agentur",
        messages=["hey!", "was genau bietet ihr an?", "klingt spannend, wie teuer?", "ok und wie läuft so ein call ab?", "können wir mal telefonieren?"],
    ),
]


def _build_sim_context(
    lead_name: str,
    lead_niche: str,
    messages: list[SimMessage],
    touchpoints: int,
) -> MessageContext:
    recent = [m.text for m in messages[-8:]]
    recent_outbound = [m.text for m in messages if m.role == "bot"][-5:]
    return MessageContext(
        lead_id=0,
        close_lead_id="sim_lead",
        lead_name=lead_name,
        primary_phone="+491234567890",
        primary_email=None,
        sender_email="primary@example.com",
        external_context_blurb=f"{lead_name} betreibt eine {lead_niche}.",
        close_story_context=None,
        resource_nudge_context=None,
        recent_messages=recent,
        recent_outbound_texts=recent_outbound,
        touchpoints_count=touchpoints,
        booked=False,
        stopped=False,
        handoff=False,
        has_upcoming_meeting=False,
        close_hints=[],
        metadata={"simulation": True},
    )


@router.post("/api/sandbox/simulate")
async def simulate_message(
    req: SimRequest,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    """Simulate a single bot response given conversation history."""
    touchpoints = sum(1 for m in req.messages if m.role == "bot")
    context = _build_sim_context(req.lead_name, req.lead_niche, req.messages, touchpoints)

    start = time.time()
    try:
        manager = await orchestrator.agentic.manager(context)
        specialist = await orchestrator.agentic.specialist(manager.route, context, manager)
        review = await orchestrator.agentic.reviewer(context, manager, specialist)
        reviewed = review_message_text(context, specialist, review)
        elapsed = round(time.time() - start, 1)

        return {
            "response": reviewed.final_text,
            "route": manager.route,
            "intent": specialist.intent.value if specialist.intent else "?",
            "stage": specialist.stage,
            "issues": reviewed.issues,
            "elapsed_seconds": elapsed,
            "approved": reviewed.approve,
        }
    except Exception as e:
        return {"error": str(e)[:200], "elapsed_seconds": round(time.time() - start, 1)}


_batch_result: dict[str, Any] = {"status": "idle", "results": [], "progress": ""}


@router.post("/api/sandbox/batch")
async def batch_simulate(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, str]:
    """Start batch simulation in background. Poll /api/sandbox/batch/status for results."""
    import asyncio
    global _batch_result

    if _batch_result.get("status") == "running":
        return {"status": "already_running"}

    _batch_result = {"status": "running", "results": [], "progress": "Starte..."}

    async def _run():
        global _batch_result
        results = []
        for i, scenario in enumerate(SKEPTICAL_SCENARIOS):
            _batch_result["progress"] = f"Szenario {i+1}/{len(SKEPTICAL_SCENARIOS)}: {scenario.name}"
            conversation: list[SimMessage] = []
            exchanges = []

            for lead_msg in scenario.messages:
                conversation.append(SimMessage(role="lead", text=lead_msg))
                touchpoints = sum(1 for m in conversation if m.role == "bot")
                context = _build_sim_context(scenario.lead_name, scenario.lead_niche, conversation, touchpoints)

                try:
                    manager = await orchestrator.agentic.manager(context)
                    specialist = await orchestrator.agentic.specialist(manager.route, context, manager)
                    review = await orchestrator.agentic.reviewer(context, manager, specialist)
                    reviewed = review_message_text(context, specialist, review)
                    bot_text = reviewed.final_text
                    conversation.append(SimMessage(role="bot", text=bot_text))
                    exchanges.append({"lead": lead_msg, "bot": bot_text, "route": manager.route, "issues": reviewed.issues})
                except Exception as e:
                    exchanges.append({"lead": lead_msg, "bot": f"[ERROR: {str(e)[:80]}]", "route": "error", "issues": [str(e)[:80]]})

            results.append({"scenario": scenario.name, "lead_name": scenario.lead_name, "lead_niche": scenario.lead_niche, "exchanges": exchanges})

        _batch_result = {"status": "done", "results": results, "progress": "Fertig"}

    asyncio.create_task(_run())
    return {"status": "started"}


@router.get("/api/sandbox/batch/status")
def batch_status() -> dict[str, Any]:
    return _batch_result


@router.get("/api/sandbox/scenarios")
def list_scenarios() -> list[dict[str, Any]]:
    return [{"name": s.name, "lead_name": s.lead_name, "niche": s.lead_niche, "messages": s.messages} for s in SKEPTICAL_SCENARIOS]


SANDBOX_HTML = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Setter Sandbox</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0a0a0a; color: #e0e0e0; padding: 20px; max-width: 900px; margin: 0 auto; }
  h1 { font-size: 1.4em; margin-bottom: 6px; color: #fff; }
  .subtitle { color: #666; font-size: 0.85em; margin-bottom: 20px; }
  a { color: #4ade80; text-decoration: none; }

  .tabs { display: flex; gap: 8px; margin-bottom: 20px; }
  .tab { padding: 8px 16px; background: #1a1a1a; border: 1px solid #2a2a2a; border-radius: 8px; cursor: pointer; font-size: 0.85em; }
  .tab.active { background: #4ade80; color: #0a0a0a; border-color: #4ade80; font-weight: 600; }

  .panel { display: none; }
  .panel.active { display: block; }

  /* Chat Sandbox */
  .sim-config { display: flex; gap: 12px; margin-bottom: 16px; }
  .sim-config input { background: #1a1a1a; border: 1px solid #2a2a2a; border-radius: 6px; padding: 8px 12px; color: #e0e0e0; font-size: 0.85em; flex: 1; }
  .chat-box { background: #111; border: 1px solid #2a2a2a; border-radius: 10px; padding: 16px; min-height: 300px; max-height: 500px; overflow-y: auto; margin-bottom: 12px; }
  .sim-msg { margin-bottom: 10px; padding: 8px 12px; border-radius: 8px; max-width: 80%; font-size: 0.85em; line-height: 1.4; }
  .sim-msg.lead { background: #1e3a2f; margin-right: auto; }
  .sim-msg.bot { background: #1e2a3a; margin-left: auto; }
  .sim-msg .meta { font-size: 0.7em; color: #555; margin-top: 4px; }
  .sim-msg.typing { background: #1e2a3a; margin-left: auto; opacity: 0.5; font-style: italic; }
  .input-row { display: flex; gap: 8px; }
  .input-row input { flex: 1; background: #1a1a1a; border: 1px solid #2a2a2a; border-radius: 8px; padding: 10px 14px; color: #e0e0e0; font-size: 0.9em; }
  .input-row input:focus { border-color: #4ade80; outline: none; }
  .btn { padding: 8px 16px; border: none; border-radius: 8px; cursor: pointer; font-weight: 500; font-size: 0.85em; }
  .btn:hover:not(:disabled) { opacity: 0.8; }
  .btn:disabled { opacity: 0.4; cursor: default; }
  .btn-send { background: #4ade80; color: #0a0a0a; }
  .btn-reset { background: #333; color: #aaa; }
  .btn-batch { background: #a855f7; color: white; padding: 10px 20px; font-size: 0.9em; }

  /* Batch results */
  .scenario { background: #1a1a1a; border: 1px solid #2a2a2a; border-radius: 10px; margin-bottom: 16px; overflow: hidden; }
  .scenario-header { padding: 12px 16px; font-weight: 600; border-bottom: 1px solid #2a2a2a; display: flex; justify-content: space-between; }
  .scenario-body { padding: 12px; }
  .exchange { margin-bottom: 12px; }
  .exchange .lead-msg { color: #4ade80; font-size: 0.85em; margin-bottom: 4px; }
  .exchange .bot-msg { color: #93c5fd; font-size: 0.85em; padding-left: 12px; border-left: 2px solid #2a2a2a; }
  .exchange .route-tag { font-size: 0.7em; color: #666; }
  .loading { color: #666; font-style: italic; padding: 20px; text-align: center; }
</style>
</head>
<body>

<h1>Setter Sandbox</h1>
<div class="subtitle">Prompt testen ohne echte Nachrichten zu senden · <a href="/dashboard">← Dashboard</a></div>

<div class="tabs">
  <div class="tab active" onclick="switchTab('chat')">Live Chat</div>
  <div class="tab" onclick="switchTab('batch')">Batch Test (7 Szenarien)</div>
</div>

<div class="panel active" id="panel-chat">
  <div class="sim-config">
    <input id="sim-name" value="Max" placeholder="Lead Name">
    <input id="sim-niche" value="Social Media Agentur" placeholder="Nische">
    <button class="btn btn-reset" onclick="resetChat()">Reset</button>
  </div>
  <div class="chat-box" id="chat-box"></div>
  <div class="input-row">
    <input id="sim-input" placeholder="Schreib als Lead..." onkeydown="if(event.key==='Enter')sendSim()">
    <button class="btn btn-send" id="sim-send-btn" onclick="sendSim()">Senden</button>
  </div>
</div>

<div class="panel" id="panel-batch">
  <p style="margin-bottom:12px;color:#888;font-size:0.85em">Simuliert 7 skeptische Lead-Szenarien und zeigt wie der Bot jeweils reagiert. Dauert ~2 Minuten.</p>
  <button class="btn btn-batch" id="batch-btn" onclick="runBatch()">Alle Szenarien testen</button>
  <div id="batch-results" style="margin-top:16px"></div>
</div>

<script>
const API = '';
let simMessages = [];

function switchTab(tab) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  event.target.classList.add('active');
  document.getElementById('panel-' + tab).classList.add('active');
}

function resetChat() {
  simMessages = [];
  document.getElementById('chat-box').innerHTML = '<div style="color:#555;text-align:center;padding:40px">Schreib die erste Nachricht als Lead</div>';
}

function renderChat() {
  const box = document.getElementById('chat-box');
  box.innerHTML = simMessages.map(m => `
    <div class="sim-msg ${m.role}">
      ${escHtml(m.text)}
      ${m.meta ? '<div class="meta">' + m.meta + '</div>' : ''}
    </div>
  `).join('');
  box.scrollTop = box.scrollHeight;
}

async function sendSim() {
  const input = document.getElementById('sim-input');
  const btn = document.getElementById('sim-send-btn');
  const text = input.value.trim();
  if (!text) return;

  simMessages.push({ role: 'lead', text });
  input.value = '';
  renderChat();

  // Show typing indicator
  const box = document.getElementById('chat-box');
  box.innerHTML += '<div class="sim-msg typing" id="typing">Generiert Antwort...</div>';
  box.scrollTop = box.scrollHeight;
  btn.disabled = true;
  btn.textContent = '...';

  const res = await fetch(API + '/api/sandbox/simulate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      lead_name: document.getElementById('sim-name').value,
      lead_niche: document.getElementById('sim-niche').value,
      messages: simMessages.map(m => ({ role: m.role, text: m.text })),
    })
  });
  const data = await res.json();

  document.getElementById('typing')?.remove();
  btn.disabled = false;
  btn.textContent = 'Senden';

  if (data.error) {
    simMessages.push({ role: 'bot', text: '[ERROR] ' + data.error, meta: 'Fehler' });
  } else {
    const meta = data.route + ' · ' + (data.issues?.length ? data.issues.join(', ') : 'ok') + ' · ' + data.elapsed_seconds + 's';
    simMessages.push({ role: 'bot', text: data.response, meta });
  }
  renderChat();
}

async function runBatch() {
  const btn = document.getElementById('batch-btn');
  const container = document.getElementById('batch-results');
  btn.disabled = true;
  btn.textContent = 'Läuft...';
  container.innerHTML = '<div class="loading">Simuliere 7 Szenarien... das dauert ~2 Minuten</div>';

  const res = await fetch(API + '/api/sandbox/batch', { method: 'POST' });
  const results = await res.json();

  btn.disabled = false;
  btn.textContent = 'Nochmal testen';

  container.innerHTML = results.map(r => `
    <div class="scenario">
      <div class="scenario-header">
        <span>${r.scenario}</span>
        <span style="color:#666;font-weight:400">${r.lead_name} · ${r.lead_niche}</span>
      </div>
      <div class="scenario-body">
        ${r.exchanges.map(e => `
          <div class="exchange">
            <div class="lead-msg">→ ${escHtml(e.lead)}</div>
            <div class="bot-msg">${escHtml(e.bot)} <span class="route-tag">[${e.route}]</span></div>
          </div>
        `).join('')}
      </div>
    </div>
  `).join('');
}

function escHtml(s) { const d = document.createElement('div'); d.textContent = s || ''; return d.innerHTML; }

resetChat();
</script>
</body>
</html>"""


@router.get("/sandbox", response_class=HTMLResponse)
async def sandbox_page():
    return SANDBOX_HTML
