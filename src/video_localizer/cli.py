from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, audio as audio_tools, blind, bundles, captions, curation, evidence, learning, library, media, retention, source_state, workflow
from .common import CODE_ROOT, ROOT, WorkflowError, file_hash, get_run, guarded, inside, load_key, read_json, require, write_json
from .kie import KieClient, AUDIO_MODELS
from .knowledge import context_for, reflect, retrieve, source_references
from .model_routing import policy as routing_policy, selected


def doctor(online=False):
    from .runtime import report as runtime_report
    tools = media.tools_available()
    try:
        load_key()
        key = "configured_value_withheld"
    except WorkflowError:
        key = "missing"
    result = {"version": __version__, "python": sys.version.split()[0], "media_tools": tools,
              "workspace": str(ROOT), "code_root": str(CODE_ROOT),
              "kie_key": key, "scope": "Local readiness; no model generation proof"}
    result['runtime'] = runtime_report(CODE_ROOT)
    from .readiness import inspect as inspect_readiness
    result['route_readiness'] = inspect_readiness(CODE_ROOT)
    result['model_routing'] = routing_policy(ROOT)
    for relative in ("config/workspace.json", "config/quality.json", "knowledge/index.json", "config/mcp.json"):
        read_json(ROOT / relative)
    if online:
        result["kie_credits"] = KieClient().credits()
        result["scope"] = "Authenticated credit read; model generation still needs a real task"
    return result


@guarded
def capture(run, review_candidate=None):
    candidate = review_candidate if review_candidate is not None else read_json(run / "outputs/candidate.json")
    source = inside(run, candidate["path"])
    require(file_hash(source) == candidate["sha256"], "Capture candidate video changed")
    directory = run / "review" / candidate["sha256"][:12]
    directory.mkdir(parents=True, exist_ok=True)
    media.capture_overview(source, directory)
    actual = media.probe(source)
    if actual["has_audio"] and not (directory / "audio.wav").is_file():
        media.ffmpeg(["-i", source, "-vn", "-ac", "1", "-ar", "16000", directory / "audio.wav"])
    duration = actual["duration"]
    video_stream = next(stream for stream in actual["raw"]["streams"] if stream["codec_type"] == "video")
    video_end = min(duration, float(video_stream.get("duration", duration)))
    boundary_frames = ((directory / "boundary-start.jpg", 0),
                       (directory / "boundary-end.jpg", max(0, video_end-0.05)))
    frame_requests = list(boundary_frames)
    plan_path = run / "plan.json"
    plan = read_json(plan_path) if plan_path.exists() else None
    if plan is not None and plan["id"] == candidate["plan_id"]:
        for segment in plan["segments"][1:]:
            for label, offset in (("pre", -1/30), ("at", 0), ("post", 1/30)):
                image = directory / f"seam-{segment['id']}-{label}.jpg"
                frame_requests.append((image, max(0, min(duration-0.05, segment["start"]+offset))))
    inventory = read_json(run / "analysis/inventory.json")
    if inventory.get("audio", {}).get("has_speech") is True:
        # Decode around each planned word/phrase, including one-frame pre/post.
        for item in captions.track(inventory):
            for index, unit in enumerate(item["units"]):
                times = (unit["start"]-1/30, unit["start"], (unit["start"]+unit["end"])/2,
                         unit["end"]-1/30, unit["end"])
                for position, timestamp in enumerate(times):
                    frame = directory / f"caption-{item['id']}-{index:03d}-{position}.jpg"
                    frame_requests.append((frame, max(0, min(video_end-.05, timestamp))))
    media.capture_stills(source, frame_requests, actual)
    for image, _ in boundary_frames:
        require(image.is_file(), "Boundary frame was not decoded; inspect the actual video stream timeline")
    audio_check = audio_tools.evaluate_cached(run, workflow.source_path(run), source, inventory["audio"],
                                              read_json(run / "analysis/media.json")["duration"])
    write_json(directory / "audio-report.json", audio_check)
    if inventory.get("audio", {}).get("has_speech") is True:
        report = directory / "caption-sync.json"
        if not report.exists():
            wav = directory / "audio.wav"
            asset = {"path": wav.relative_to(run).as_posix(), "sha256": file_hash(wav)} if wav.is_file() else {}
            write_json(report, captions.review_template(run, candidate, inventory, asset))
    from .review_probes import generate as whole_scene_probes
    probes = whole_scene_probes(run, candidate)
    restoration = None
    if plan is not None and plan['id'] == candidate['plan_id'] and plan.get('restoration_probe_contract') == 1:
        from .restoration_probes import generate as restoration_probes
        restoration = restoration_probes(run, candidate, plan)
    record = {"video_sha256": file_hash(source), "review_probes": probes,
              "restoration_probes": restoration, "files": {path.relative_to(run).as_posix(): file_hash(path)
              for path in sorted(directory.rglob('*')) if path.is_file()},
              "sampling_fps": 2, "limitation": "Sampling can miss transient defects; inspect boundary frames/full playback as needed"}
    write_json((run / "review" if review_candidate is None else directory) / "capture.json", record)
    return {"capture": str(directory.relative_to(ROOT)), "files": len(record["files"]), "review_probes": probes}


def status(run, *, read_navigation=read_json):
    record = read_navigation(run / "run.json")
    jobs = [read_json(path) for path in sorted((run / "jobs").glob("*.json"))]
    quality = read_navigation(run / "outputs/quality.json") if (run / "outputs/quality.json").exists() else None
    state = "created"
    plan = None
    plan_error = None
    preparation_blockers = []
    style_state = None
    if (run / "analysis/inventory.json").exists():
        state = "awaiting_agent_inventory"
        inventory = read_navigation(run / 'analysis/inventory.json')
        if all(inventory.get('coverage', {}).get(key, {}).get('status') == 'reviewed'
               for key in ('visual', 'speech', 'timeline')):
            state = 'needs_planning'
            # Planning cannot consume an unreviewed master. Report the real
            # checkpoint, without changing any artifact or supplying a pass.
            if not (run / 'plan.json').exists():
                from .prepared import verify_for_production
                for shot in inventory.get('shots', []):
                    if shot.get('prepared_video'):
                        try:
                            verify_for_production(run, shot['prepared_video'], record['source_sha256'])
                        except (WorkflowError, OSError, KeyError, ValueError) as exc:
                            preparation_blockers.append({'shot': shot['id'], 'reason': str(exc)})
                if preparation_blockers:
                    state = 'needs_neutral_review'
                from .source_styles import status as style_status
                style_state = style_status(run, inventory)
                if state == 'needs_planning' and style_state['blockers']:
                    state = 'awaiting_source_styles'
    if (run / "plan.json").exists():
        try:
            plan = workflow.current_plan(run)
            state = "planned"
        except WorkflowError as exc:
            plan_error = str(exc)
            state = "needs_replanning"
    if state == "planned" and jobs:
        relevant = [job for job in jobs if job["plan_id"] == plan["id"]]
        if any(job["state"] in ("ambiguous", "submitting", "preparing") for job in relevant):
            state = "needs_reconciliation"
        elif any(job["state"] in workflow.PENDING_POLL_STATES for job in relevant):
            state = "awaiting_model"
    candidate_holds = []
    if (run / "outputs/candidate.json").exists() and state not in ("needs_replanning", "needs_reconciliation"):
        candidate = read_navigation(run / "outputs/candidate.json")
        if plan is not None and candidate["plan_id"] == plan["id"]:
            state = "needs_review"
            review_path = run / ("review/fast-review.json" if candidate.get("mode") == "fast" or
                                 (quality or {}).get("scope") == "fast-basic" else "review/review.json")
            if quality and quality["video_sha256"] == candidate["sha256"] and quality["plan_id"] == candidate["plan_id"] and (
                    quality.get("review_sha256") is None or review_path.exists() and file_hash(review_path) == quality["review_sha256"]):
                state = "ready_to_deliver" if quality["decision"] == "pass" else "needs_revision"
            if (run / "outputs/delivery.json").exists() and state == "ready_to_deliver":
                delivery = read_navigation(run / "outputs/delivery.json")
                final = inside(run, delivery["video"])
                if delivery["sha256"] == candidate["sha256"] and final.exists() and file_hash(final) == delivery["sha256"]:
                    state = "delivered"
            from .quality_holds import active
            candidate_holds = active(record["source_sha256"], candidate["sha256"], run.parent.parent)
            if candidate_holds:
                state = "quality_feedback_requires_revision"
    completion = run / 'outputs/completion.json'
    if completion.is_file():
        completed = read_navigation(completion)
        final = run / 'outputs/final.mp4'
        if final.is_file() and file_hash(final) == completed.get('video_sha256'):
            from .work_packet import _completion_navigation
            state = _completion_navigation(run, record['source_sha256'], completed, read_navigation=read_navigation)['state_hint']
    return {"state": state, "run": {key: value for key, value in record.items() if key != "state"},
            "jobs": jobs, "quality": quality, "candidate_quality_holds": candidate_holds, "plan_error": plan_error, 'preparation_blockers': preparation_blockers, 'source_styles': style_state}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Agent-operated advertisement video localization")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    from .ledger_cli import configure as configure_ledger
    configure_ledger(commands)
    command = commands.add_parser("doctor", help="Local tools/config; --online checks KIE credits only")
    command.add_argument("--online", action="store_true")
    commands.add_parser("check", help="Run tests with this same working Python interpreter")
    commands.add_parser('kie-authorization', help='Show this workspace owner authorization, without credentials')
    commands.add_parser('resources', help='Show local compute owners and free disk space; never cleans or unlocks')
    commands.add_parser('model-routing', help='Show Codex responsibilities and the five specialist model roles')
    command = commands.add_parser('codex-packet', help='Bind actual images and project knowledge for Codex recognition or image editing')
    command.add_argument('run')
    command.add_argument('--stage', choices=['recognize', 'image'], default='recognize')
    command.add_argument('--spec', help='Run-relative JSON with optional images and instructions')
    command.add_argument('--context-references', action='store_true',
                         help='Use hash-bound knowledge paths instead of embedding their text')
    command = commands.add_parser('codex-result', help='Register actual Codex observations/edited images; never auto-approve')
    command.add_argument('run')
    command.add_argument('packet')
    command.add_argument('report')
    command = commands.add_parser('asr', help='Whisper small transcription of actual audio; no acceptance claim')
    command.add_argument('run')
    command.add_argument('--audio')
    command.add_argument('--model', choices=[selected('asr')], default=selected('asr'))
    command.add_argument('--download', action='store_true')
    command.add_argument('--no-vad', action='store_true')
    command.add_argument('--language', help='Optional recognition hint, not independent language detection')
    command = commands.add_parser('audio-mix', help='Resume the existing narration-plan mixer without rewriting scripts')
    command.add_argument('run')
    command = commands.add_parser('maintain', help='Incremental housekeeping; --close verifies managed delivery then queues lifecycle cleanup; legacy workspaces preserve then retire')
    command.add_argument('run')
    command.add_argument('--close', action='store_true')
    command = commands.add_parser('scratch-register', help='Register one rebuildable task-owned work/runs/RUN file')
    command.add_argument('run')
    command.add_argument('path')
    command.add_argument('--reason', required=True)
    command = commands.add_parser('work-packet', help='Read current blockers, exact job IDs and stage-specific AI work/knowledge')
    command.add_argument('run')
    command.add_argument('--stage', choices=['source', 'translation', 'neutral', 'render', 'review', 'delivery'])
    packet_options = command.add_mutually_exclusive_group()
    packet_options.add_argument('--checkpoint', action='store_true', help='Return the full packet and a checkpoint for this session')
    packet_options.add_argument('--since', metavar='TOKEN', help='Return current gates and changed repeatable sections')
    command = commands.add_parser('visual-evidence', help='Generate native-size comparison evidence and pending per-instance templates')
    command.add_argument('run')
    command.add_argument('--stage', choices=['neutral', 'final'], default='final')
    command.add_argument('--shot')
    command.add_argument('--no-decode-cache', action='store_true',
                         help='Decode new evidence from media; keep existing immutable bundles and review gates')
    command = commands.add_parser('visual-review', help='Record ONE attributed instance observation; never auto-fill pass')
    command.add_argument('run')
    command.add_argument('manifest')
    command.add_argument('observation')
    command = commands.add_parser('visual-notes', help='Expand concise individual notes; explicit coverage and decisions required')
    command.add_argument('run')
    command.add_argument('manifest')
    command.add_argument('notes')
    command = commands.add_parser('visual-pages', help='Build reusable native-pixel galleries without approving evidence')
    command.add_argument('run')
    command.add_argument('manifest')
    command.add_argument('--instance', required=True)
    command.add_argument('--max-height', type=int, default=1600)
    command.add_argument('--columns', type=int, default=1, help='Native-pixel gallery columns, 1..4; no frame sampling')
    command.add_argument('--layer', default='all', help='Actual strip layer label: all, source, neutral-0, final')
    command.add_argument('--after-frame', type=int)
    command.add_argument('--limit', type=int, default=2, help='At most four native gallery pages per response')
    command = commands.add_parser('repair-preflight', help='Risk windows for source cuts, blurred text and watermark edges; never approval')
    command.add_argument('run')
    command = commands.add_parser('repair-run', help='Execute a source-bound local repair recipe with durable trial budget')
    command.add_argument('run')
    command.add_argument('recipe')
    command.add_argument('--probe', action='store_true')
    command.add_argument('--extension-reason')
    command = commands.add_parser('repair-reconcile', help='Resolve a dead local repair process after checking operation locks')
    command.add_argument('run')
    command.add_argument('--reason', required=True)
    command = commands.add_parser('run-prune', help='Evict superseded generated comparison pictures after run-preserve')
    command.add_argument('run')
    command.add_argument('--execute', action='store_true')
    command.add_argument('--expect')
    command = commands.add_parser('run-prune-versions', help='Retire explicitly selected obsolete videos with independent failure evidence')
    command.add_argument('run')
    command.add_argument('spec')
    command.add_argument('--execute', action='store_true')
    command.add_argument('--expect')
    command = commands.add_parser('visual-release-neutral', help='Release a neutral shot only after all individual observations pass')
    command.add_argument('run')
    command.add_argument('--shot', required=True)
    command = commands.add_parser('font-bind', help='Bind an actual family/weight as a glyph-checked single-face run-local font')
    command.add_argument('run')
    font_choice = command.add_mutually_exclusive_group(required=True)
    font_choice.add_argument('--family')
    font_choice.add_argument('--font-path', help='Actual available TTF/OTF/TTC, including real italic/decorative faces')
    command.add_argument('--face-index', type=int, default=0)
    command.add_argument('--bold', action='store_true')
    command.add_argument('--text', default='')
    command = commands.add_parser('style-capture', help='Freeze observed source typography and a few original-video frames; no image editing or paid tasks')
    command.add_argument('run')
    command.add_argument('spec', help='Run-relative attributed source-style observations')
    command.add_argument('--apply', action='store_true', help='Bind snapshot/style ids to inventory; target choices remain pending')
    command = commands.add_parser('style-reuse', help='Copy exact-source style observations, never target-language choices or approval')
    command.add_argument('run')
    command.add_argument('--from-run', required=True)
    command = commands.add_parser('fireplay-pull', help='Prepare a scoped P0-first intake queue from authenticated host summary receipts')
    command.add_argument('spec')
    command = commands.add_parser('fireplay-monitor', help='Scan all visible groups, record Agent translation decisions, or resume scoped owner follow-ups')
    command.add_argument('action', choices=['status', 'scan', 'assess', 'signal'])
    command.add_argument('--spec')
    command.add_argument('--code')
    command = commands.add_parser('fireplay-parallel', help='Plan, claim and reconcile source-scoped production delegation without creating chats or spending')
    command.add_argument('action', choices=['plan', 'status', 'update'])
    command.add_argument('code', nargs='?')
    command.add_argument('--code', dest='filter_code')
    command.add_argument('--spec')
    command = commands.add_parser('fireplay-publication-review', help='Record actual minor/major output review without changing internal quality')
    command.add_argument('code')
    command.add_argument('spec')
    command = commands.add_parser('fireplay-reuse', help='Discover, capture and prepare a reviewed historical Fireplay translation')
    command.add_argument('code')
    command.add_argument('action', choices=['search', 'capture', 'package', 'preflight', 'audit'])
    command.add_argument('--video', type=int, help='Default: 1, or all sources for audit')
    command.add_argument('--spec', help='Workspace path to the actual connector receipts or review')
    command.add_argument('--profile', choices=['quick', 'full'], default='full',
                         help='Search with the fast default production route or include exact YouTube link reverse lookup')
    command = commands.add_parser('fireplay', help='Read/register an exact Fireplay requirement through the authenticated host connector')
    command.add_argument('code')
    command.add_argument('--snapshot')
    command.add_argument('--decision')
    command = commands.add_parser('fireplay-transition', help='Journal a Fireplay status write and confirm it with a fresh platform read')
    command.add_argument('code')
    command.add_argument('action', choices=['start', 'finish'])
    command.add_argument('spec')
    command.add_argument('--execute', action='store_true')
    command.add_argument('--retry', action='store_true', help='Allow one retry after reconciling an unknown status write')
    for action in ('source', 'chat', 'start', 'return', 'dispatch', 'receipt', 'retry-upload', 'completion-check', 'close', 'status'):
        command = commands.add_parser('fireplay-' + action)
        command.add_argument('code')
        if action in ('source', 'chat', 'start', 'dispatch', 'receipt', 'retry-upload'):
            command.add_argument('--video', type=int, default=1)
        if action == 'dispatch':
            selection = command.add_mutually_exclusive_group()
            selection.add_argument('--package-index', type=int, help='Prepare or resume one frozen package without dispatching the whole batch binding')
            selection.add_argument('--batch-presign', action='store_true', help='Journal one presign request for ready frozen packages')
            selection.add_argument('--batch-import', action='store_true', help='Journal one multi-item import for all ready uploaded packages')
            selection.add_argument('--retry-import', nargs=2, metavar=('LOCALE', 'SPEC'),
                                   help='Retry one unresolved material import using the verified file resource')
        if action in ('source', 'chat'):
            command.add_argument('--receipt')
        if action == 'chat':
            command.add_argument('--release-reservation', action='store_true')
        if action == 'source':
            command.add_argument('--download', action='store_true')
        if action in ('chat', 'dispatch', 'retry-upload'):
            command.add_argument('--execute', action='store_true', help='Journal dispatch BEFORE the host connector call; does not itself call Fireplay/Codex')
        if action == 'retry-upload':
            command.add_argument('locale')
        if action in ('start', 'return', 'receipt', 'retry-upload', 'completion-check'):
            if action == 'receipt':
                command.add_argument('operation')
            command.add_argument('spec')
    command = commands.add_parser('budget-open', help='Host/operator: register one actual human request, never a worker run or retry')
    command.add_argument('spec')
    command = commands.add_parser('budget-bind', help='Bind an existing or derived run to the same request budget')
    command.add_argument('run')
    command.add_argument('--parent-run')
    command = commands.add_parser('budget-status', help='Read whole-request spending across all runs and batches')
    command.add_argument('id')
    command = commands.add_parser('budget-amend', help='Host/operator: apply an attributed user budget amendment without clearing spending')
    command.add_argument('id')
    command.add_argument('spec')
    command = commands.add_parser('fast-register', help='Bind a native-timing composition and open basic review; never auto-pass')
    command.add_argument('run')
    command.add_argument('recipe')
    command = commands.add_parser('text-timing', help='Read-only source-event / target-speech timing and overlap diagnostics; no models or automatic pass')
    command.add_argument('run')
    command = commands.add_parser('style-layer', help='Batch bound-font phrases and a few reviewed artwork PNGs into a native-timing alpha layer; no models or source erasure')
    command.add_argument('run')
    command.add_argument('spec')
    command.add_argument('--apply', action='store_true', help='Bind selected target instances and shot surface layer; replan and review remain required')
    command = commands.add_parser('finalize', help='Deliver the best complete translated video with disclosed issues, without quality approval')
    command.add_argument('run')
    command.add_argument('spec', nargs='?', default='review/finalization.json')
    command = commands.add_parser('compose-best', help='Compose existing translated shot layers and best plates without strict visual approval or model calls')
    command.add_argument('run')
    command = commands.add_parser('reuse-neutral', help='Bind a reviewed exact-source neutral master without locale decisions')
    command.add_argument('run')
    command.add_argument('--from-run', required=True)
    command.add_argument('--source-shot', required=True)
    command.add_argument('--target-shot', required=True)
    command = commands.add_parser('pilot-compare', help='Capture the hardest instance with full source, base and pilot frames')
    command.add_argument('run')
    command.add_argument('--instance', required=True)
    command.add_argument('--video', required=True)
    group = command.add_mutually_exclusive_group()
    group.add_argument('--base')
    group.add_argument('--base-limit')
    command = commands.add_parser('batch-create', help='Create locale runs sharing the registered per-language request budget')
    command.add_argument('id')
    command.add_argument('video')
    command.add_argument('--targets', nargs='+', required=True)
    command.add_argument('--brief', default='完整本地化广告，保留品牌、音乐、音效和运动。')
    command.add_argument('--reused', action='store_true', help='Use an explicitly registered new reuse request budget')
    for name in ('batch-status', 'batch-approve', 'batch-run'):
        command = commands.add_parser(name)
        command.add_argument('id')
        if name == 'batch-status':
            command.add_argument('--poll', action='store_true',
                                 help='Check recorded pending model tasks across the batch and return a compact receipt')
        if name == 'batch-run':
            command.add_argument('--deliver', action='store_true')
        if name == 'batch-approve':
            command.add_argument('--best-available', action='store_true',
                                 help='Expand from a finalized complete fast pilot while retaining its disclosed issues; no quality/master approval')
    command = commands.add_parser('production', help='Resume local plan/render/capture/quality steps; never invent reviews or submit paid tasks')
    command.add_argument('run')
    command.add_argument('--deliver', action='store_true')
    command.add_argument('--force-render', action='store_true')
    command = commands.add_parser('improvement-record', help='Preserve observed before/after/control evidence and a missed-review cause in the knowledge queue; never auto-approve')
    command.add_argument('run')
    command.add_argument('spec')
    command = commands.add_parser('timing', help='Report measured stage durations and unobserved gaps')
    command.add_argument('run')
    command = commands.add_parser('tts-packet', help='Build a reusable exact-copy TTS packet without calling KIE')
    command.add_argument('run')
    command.add_argument('--voice', required=True)
    command.add_argument('--estimate', required=True, type=float)
    command.add_argument('--speech-ids', nargs='+')
    command.add_argument('--fallback-voices', help='Run-relative JSON mapping backup models and speech IDs to verified voice IDs')
    command = commands.add_parser('local-tts', help='Reuse existing hash-bound local narration takes; new speech uses tts-packet')
    command.add_argument('run')
    command.add_argument('spec')
    command = commands.add_parser('close-failure', help='Preserve attributed preproduction failures without inventing a final candidate')
    command.add_argument('run')
    command.add_argument('spec')
    command = commands.add_parser("workspace-init", help="Create an independent workspace with public knowledge and policy")
    command.add_argument("destination")
    command = commands.add_parser("workspace-export", help="Create a fresh runnable source copy without local data or credentials")
    command.add_argument("destination")
    command = commands.add_parser("workspace-verify", help="Verify an exported source/public knowledge baseline")
    command.add_argument("directory")
    command = commands.add_parser("storage-report", help="Read-only lifecycle and storage inventory")
    command.add_argument("--duplicates", action="store_true", help="Hash files to measure repeated logical bytes; never deletes")
    for action in ('storage-sweep', 'storage-reset'):
        command = commands.add_parser(action, help='Preview or execute workspace-authorized expiry/reset with independent records and a current fingerprint')
        command.add_argument('--execute', action='store_true')
        command.add_argument('--expect')
    command = commands.add_parser("storage-policy", help="Show/set advisory storage limits; never deletes")
    command.add_argument("action", choices=["show", "set"], nargs="?", default="show")
    command.add_argument("--area", choices=["runs", "outputs", "media"])
    command.add_argument("--max-count", type=int)
    command.add_argument("--max-gib", type=float)
    command.add_argument("--minimum-free-gib", type=float)
    commands.add_parser("storage-plan", help="Read-only limit/closure report; no automatic eviction")
    commands.add_parser("delivery-index", help="Refresh a portable video browsing page without media copies")
    command = commands.add_parser("quality-hold", help="Record an evidence-bound quality objection without rewriting history")
    command.add_argument("spec")
    commands.add_parser("knowledge-audit", help="Verify permanent knowledge without depending on runs or outputs")
    command = commands.add_parser("knowledge-queue", help="Show unresolved adoption/revision work, not more automatic candidates")
    command.add_argument("--include-closed", action="store_true")
    command = commands.add_parser("knowledge-review", help="Record an attributed adoption, gap, or historical-only decision")
    command.add_argument("spec")
    command = commands.add_parser("candidate-archive", help="Preview or archive fully accounted candidate originals with provenance")
    command.add_argument("path")
    command.add_argument("--execute", action="store_true")
    command.add_argument("--expect")
    command = commands.add_parser("knowledge-use", help="Bind actual use/non-use feedback to plan, video and evidence")
    command.add_argument("run")
    command.add_argument("spec")
    command = commands.add_parser("language-resolve", help="Resolve the project's target-language aliases without a video")
    command.add_argument("language")
    command = commands.add_parser("knowledge-evidence", help="Append reviewed independent evidence without rewriting historical cases")
    command.add_argument("spec")
    command = commands.add_parser("source-find", help="Find verified exact-source extraction snapshots")
    command.add_argument("source_sha256")
    for name in ("source-save", "run-preserve", "run-delete"):
        command = commands.add_parser(name)
        command.add_argument("run")
        if name == "run-delete":
            command.add_argument("--execute", action="store_true", help="Delete only after preservation and all gates pass")
            command.add_argument("--expect", help="Exact fingerprint returned by the latest ready preview")
    command = commands.add_parser("hooks", help="Project-owned knowledge maintenance; no paid media models")
    command.add_argument("action", choices=["status", "baseline", "run", "prepare", "apply"])
    command.add_argument("--due", action="store_true", help="Only run after project daily time, once per successful sweep")
    command.add_argument("--response", help="Project-relative structured answer from any reasoning engine")
    command.add_argument("--include-existing", action="store_true", help="Initialize a new checkpoint with existing open sources still pending")
    command = commands.add_parser("knowledge-promote", help="Publish a reviewed method and independent evidence using a sourced spec")
    command.add_argument("spec")
    command = commands.add_parser("archive", help="Create a standalone local delivery/reuse package")
    command.add_argument("run")
    command = commands.add_parser("archive-verify", help="Check all bytes within a standalone package")
    command.add_argument("package")
    command = commands.add_parser("archive-restore", help="Restore a historical package into a new working run")
    command.add_argument("package")
    command.add_argument("--id", required=True)
    command = commands.add_parser("library-find", help="Find exact-source packages, reporting expired packages honestly")
    command.add_argument("source_sha256")
    command.add_argument("--target")
    command = commands.add_parser("model-task", aliases=["audio-task"], help="Inspect historical packets or submit current Gemini TTS/Wan tasks")
    command.add_argument("run")
    command.add_argument("packet")
    command.add_argument("--execute", action="store_true")
    command.add_argument("--retry-failed", action="store_true")
    command.add_argument("--retry-upload", action="store_true", help="Recover a proven pre-dispatch asset failure using its existing reservation")
    command = commands.add_parser("tts-fallback", help="Prepare the next compatible TTS route after a settled provider failure")
    command.add_argument("run")
    command.add_argument("packet", help="Current, finalized Gemini TTS packet")
    command.add_argument("failed_job")
    command.add_argument("--failed-run", help="Evidence run from the same source and original request budget")
    command.add_argument("--speech-id", action="append", help="Only prepare this missing speech line. Repeat to select several.")
    command.add_argument("--voice", action="append", help="Use ElevenLabs with SPEECH_ID=OFFICIAL_VOICE_ID. Repeat per selected line.")
    command.add_argument("--prefer-v3", action="store_true", help=argparse.SUPPRESS)
    command.add_argument("--combine", action="store_true", help="Prepare contiguous speech IDs as one ElevenLabs request for later alignment.")
    command = commands.add_parser("captions", help="Compile reviewed final-mix alignment; --apply updates inventory, no paid call")
    command.add_argument("run")
    command.add_argument("--alignment", required=True, help="Run-relative reviewed alignment JSON")
    command.add_argument("--apply", action="store_true")
    command = commands.add_parser("caption-check", help="Read-only audiovisual caption gate; does not regenerate video")
    command.add_argument("run")
    command = commands.add_parser("audio-transcribe", help="Independent KIE NVIDIA transcription with word timing; poll the recorded job")
    command.add_argument("run")
    command.add_argument("--candidate", action="store_true")
    command.add_argument("--retry-failed", action="store_true", help="One bounded retry after confirmed zero-credit terminal provider failure")
    command.add_argument("--execute", action="store_true")
    for name, label in (("init", "video"), ("ingest", "url")):
        command = commands.add_parser(name)
        command.add_argument(label)
        command.add_argument("--target", default="zh-CN")
        command.add_argument("--brief", default="将视频完整本地化为指定目标语言的自然广告，保留品牌与产品。")
        command.add_argument("--id", required=True)
    for name in ("analyze", "audio-analyze", "plan", "packet", "submit", "poll", "render", "capture", "quality", "deliver", "reflect", "context", "status"):
        command = commands.add_parser(name)
        command.add_argument("run")
        if name in ("packet", "submit"):
            command.add_argument("segment")
        if name == "submit":
            command.add_argument("--execute", action="store_true", help="Actually upload and create a paid KIE job")
            command.add_argument("--retry-failed", action="store_true", help="One explicit retry of a terminal zero-cost provider failure")
        if name == "audio-analyze":
            command.add_argument('--retry-authorization', help='Run-relative explicit user grant for one additional ambiguous audio request; original reservation retained')
            command.add_argument('--model',choices=AUDIO_MODELS,help='Explicit single model; default candidate review automatically switches on provider outage')
            command.add_argument('--model-authorization',help='Run-relative source/request-bound human grant for an alternative analysis model')
            command.add_argument('--retry-upload',action='store_true',help='Retry a journaled transport failure before model submission; preserves prior attempt and budget')
            command.add_argument('--transcribe-only',action='store_true',help='Transcribe actual candidate audio alone; does not claim comparative music/FX review')
            command.add_argument('--voice-review',action='store_true',help='Compare actual character voice distinction and consistency; requires --candidate')
            command.add_argument("--execute", action="store_true", help="Upload audio and run one journaled KIE Gemini audio analysis")
            command.add_argument("--candidate", action="store_true", help="Compare source with captured candidate; transcribe actual output and review retained music/effects")
        if name == "plan":
            command.add_argument("--experiment", choices=["local_overlay", "model_edit"])
        if name == "poll":
            command.add_argument("jobs", nargs="+", metavar="JOB",
                                 help="Recorded job IDs; multiple IDs check once each without waiting")
            command.add_argument("--wait", type=int, default=0, choices=range(46), metavar="0..45")
            command.add_argument("--read-only", action="store_true",
                                 help="Query tasks without starting preplanned TTS fallbacks")
    command = commands.add_parser("knowledge")
    command.add_argument("--target", default="zh-CN")
    command = commands.add_parser("demo", help="Generate a known synthetic English advertisement fixture")
    command.add_argument("--id", default="demo-local")
    command.add_argument("--route", choices=["local_overlay", "model_edit"], default="local_overlay")
    command.add_argument("--seconds", type=float, default=8, help="Synthetic fixture length, 1-180 seconds")
    command = commands.add_parser("blind")
    command.add_argument("action", choices=["freeze", "verify", "reveal"])
    command.add_argument("run")
    command.add_argument("candidates", nargs="*")
    args = parser.parse_args(argv)
    try:
        name = args.command
        if name == 'ledger':
            from .ledger_cli import execute as execute_ledger
            result = execute_ledger(args, ROOT)
        elif name == "doctor":
            result = doctor(args.online)
        elif name == 'model-routing':
            result = routing_policy(ROOT)
        elif name == 'kie-authorization':
            from .batches import authorization
            result = authorization(ROOT)
        elif name == 'font-bind':
            from .fonts import bind, bind_file
            require(args.font_path or args.face_index == 0, '--face-index applies to --font-path')
            require(not args.font_path or not args.bold, 'Select the actual bold/italic file with --font-path, not synthetic --bold')
            result = (bind_file(get_run(args.run), args.font_path, args.text, args.face_index) if args.font_path
                      else bind(get_run(args.run), args.family, args.bold, args.text))
        elif name == 'style-capture':
            from .source_styles import capture as capture_style
            result = capture_style(get_run(args.run), args.spec, args.apply)
        elif name == 'style-reuse':
            from .source_styles import reuse as reuse_style
            result = reuse_style(get_run(args.run), get_run(args.from_run))
        elif name == 'fireplay' or name.startswith('fireplay-'):
            from . import fireplay
            if name == 'fireplay-monitor':
                from . import fireplay_monitor
                if args.action == 'status':
                    result = fireplay_monitor.status(ROOT)
                elif args.action == 'scan':
                    result = fireplay_monitor.scan(args.spec, ROOT)
                elif args.action == 'assess':
                    result = fireplay_monitor.assess(args.code, args.spec, ROOT)
                else:
                    result = fireplay_monitor.signal(args.spec, ROOT)
            elif name == 'fireplay-parallel':
                from . import fireplay_parallel
                code = args.code or args.filter_code
                if args.action == 'status':
                    result = fireplay_parallel.status(code, ROOT)
                else:
                    require(code, 'Specify the exact requirement code')
                    if args.action == 'plan':
                        result = fireplay_parallel.plan(code, ROOT)
                    else:
                        require(args.spec, 'Provide --spec for a recorded delegation action')
                        result = fireplay_parallel.update(code, read_json(inside(ROOT, args.spec)), ROOT)
            elif name == 'fireplay-publication-review':
                from .fireplay_publication import review
                result = review(args.code, args.spec, ROOT)
            elif name == 'fireplay-reuse':
                from . import fireplay_reuse
                if args.action == 'audit':
                    from .fireplay_reuse_audit import audit
                    require(not args.spec and not (args.code == 'ALL' and args.video is not None),
                            'Audit uses CODE with an optional --video, or ALL without --video or --spec')
                    result = audit(args.code, args.video, ROOT)
                else:
                    require(args.spec or args.action == 'search', 'Capture, package and preflight require --spec')
                    operation = {'search': fireplay_reuse.search, 'capture': fireplay_reuse.capture,
                                 'package': fireplay_reuse.package, 'preflight': fireplay_reuse.preflight}[args.action]
                    options = {'profile': args.profile} if args.action == 'search' else {}
                    result = operation(args.code, inside(ROOT, args.spec) if args.spec else None,
                                       args.video if args.video is not None else 1, ROOT, **options)
            elif name == 'fireplay-close':
                from .fireplay_submission import close_delivery
                result = close_delivery(args.code, ROOT)
            elif name == 'fireplay-transition':
                from .fireplay_status_transition import transition
                result = transition(args.code, args.action, args.spec, args.execute, ROOT, retry=args.retry)
            elif name == 'fireplay-pull':
                result = fireplay.pull(args.spec, ROOT)
            elif name == 'fireplay':
                result = fireplay.register(args.code, args.snapshot, args.decision, ROOT) if args.snapshot else fireplay.lookup_packet(args.code)
            elif name == 'fireplay-source':
                result = fireplay.source(args.code, args.receipt, args.video, args.download, ROOT)
            elif name == 'fireplay-chat':
                result = fireplay.chat(args.code, args.receipt, args.video, args.execute, ROOT,
                                       release_reservation=args.release_reservation)
            elif name == 'fireplay-start':
                result = fireplay.start(args.code, args.spec, args.video, ROOT)
            elif name == 'fireplay-return':
                result = fireplay.prepare_return(args.code, args.spec, ROOT)
            elif name == 'fireplay-dispatch':
                if args.batch_presign:
                    result = fireplay.dispatch_presign_batch(args.code, args.execute, ROOT, args.video)
                elif args.batch_import:
                    result = fireplay.dispatch_import_batch(args.code, args.execute, ROOT, args.video)
                elif args.retry_import:
                    from .fireplay_retry import retry_import
                    locale, spec = args.retry_import
                    result = retry_import(args.code, locale, spec, args.execute, ROOT, args.video)
                else:
                    result = fireplay.dispatch(args.code, args.execute, ROOT, args.video, args.package_index)
            elif name == 'fireplay-retry-upload':
                from .fireplay_retry import retry_upload
                result = retry_upload(args.code, args.locale, args.spec, args.execute, ROOT, args.video)
            elif name == 'fireplay-completion-check':
                from .fireplay_submission import verify_completion
                result = verify_completion(args.code, args.spec, ROOT)
            elif name == 'fireplay-receipt':
                result = fireplay.receipt(args.code, args.operation, args.spec, ROOT, args.video)
            else:
                result = fireplay.status(args.code, ROOT)
        elif name == 'budget-open':
            from .budgets import open_request
            result = open_request(args.spec, ROOT)
        elif name == 'budget-status':
            from .budgets import status as budget_status
            result = budget_status(args.id, ROOT)
        elif name == 'budget-amend':
            from .budgets import amend_limit
            spec = read_json(args.spec)
            result = amend_limit(args.id, spec['credit_limit'], spec['authorization_ref'], spec['source_quote'],
                                 ROOT, targets=spec.get('targets'))
        elif name.startswith('batch-'):
            from . import batches, production
            if name == 'batch-create':
                result = batches.create(args.id, args.video, args.targets, args.brief, args.reused, ROOT)
            elif name == 'batch-approve':
                result = batches.approve(args.id, ROOT, best_available=args.best_available)
            elif name == 'batch-run':
                result = production.advance_batch(args.id, args.deliver, ROOT)
            elif args.poll:
                result = batches.poll_pending(args.id, ROOT)
            else:
                result = batches.status(args.id, ROOT)
        elif name == "language-resolve":
            from .languages import resolve
            result = resolve(args.language)
        elif name == "workspace-init":
            from .workspace import initialize
            result = initialize(args.destination)
        elif name in ("workspace-export", "workspace-verify"):
            from .workspace import export, verify_export
            result = export(args.destination) if name == "workspace-export" else verify_export(args.directory)
        elif name == "storage-report":
            from .storage import report
            result = report(duplicates=args.duplicates)
        elif name in ('storage-sweep', 'storage-reset'):
            from .project_storage import preview as storage_preview, execute as storage_execute
            result = (storage_execute(ROOT, args.expect, reset=name=='storage-reset') if args.execute else
                      storage_preview(ROOT, reset=name=='storage-reset'))
        elif name == "storage-policy":
            from .storage_policy import configure, settings
            if args.action == "show":
                require(not any(value is not None for value in
                                (args.area, args.max_count, args.max_gib, args.minimum_free_gib)),
                        "Use storage-policy set to change limits")
                result = settings()
            else:
                result = configure(area=args.area, max_count=args.max_count, max_gib=args.max_gib,
                                   minimum_free_gib=args.minimum_free_gib)
        elif name == "storage-plan":
            from .storage_policy import plan as storage_plan
            result = storage_plan()
        elif name == "delivery-index":
            from .delivery_index import refresh
            result = refresh()
        elif name == "quality-hold":
            from .quality_holds import record
            result = record(args.spec)
        elif name == "hooks":
            require(not args.include_existing or args.action == "baseline", "--include-existing is only valid for hooks baseline")
            if args.action == "status":
                result = curation.status(ROOT)
            elif args.action == "baseline":
                result = curation.baseline(ROOT, include_existing=args.include_existing)
            else:
                require(args.action != "apply" or args.response, "hooks apply requires --response")
                result = curation.execute(ROOT, due_only=args.due, prepare_only=args.action == "prepare",
                                          response_file=args.response if args.action == "apply" else None)
        elif name == "knowledge-audit":
            result = learning.audit(ROOT)
        elif name == "knowledge-queue":
            from .knowledge_review import queue
            result = {"items": [{k: v for k, v in row.items() if k not in {"record", "decision"}}
                                for row in queue(ROOT, args.include_closed)]}
        elif name == "knowledge-review":
            from .knowledge_review import review
            result = review(read_json(inside(ROOT, args.spec)), ROOT)
        elif name == "candidate-archive":
            from .knowledge_review import archive, archive_preview
            require(not args.execute or args.expect, "Archive requires --expect <preview fingerprint>")
            result = archive(args.path, args.expect, ROOT) if args.execute else archive_preview(args.path, ROOT)
        elif name == "knowledge-use":
            from .knowledge_usage import record
            run = get_run(args.run)
            result = record(run, read_json(inside(run, args.spec)), ROOT)
        elif name == "knowledge-evidence":
            result = evidence.supplement(args.spec, ROOT)
        elif name == "source-find":
            result = source_state.find(args.source_sha256, ROOT)
        elif name == "knowledge-promote":
            result = learning.promote(args.spec, ROOT)
        elif name == "archive-verify":
            package = inside(ROOT / "outputs", str(Path(args.package).relative_to("outputs")))
            verified = bundles.verify(package)
            result = {"decision": "pass", "files": len(verified["files"]), "metadata": verified["metadata"]}
        elif name == "archive-restore":
            import re
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", args.id), "Invalid restore run id")
            package = inside(ROOT / "outputs", str(Path(args.package).relative_to("outputs")))
            result = bundles.extract(package, inside(ROOT / "runs", args.id))
        elif name == "library-find":
            result = library.find(args.source_sha256, args.target, ROOT)
        elif name == 'resources':
            from .resources import status as resource_status
            result = resource_status(ROOT)
        elif name == "check":
            import subprocess
            return subprocess.run([sys.executable, str(CODE_ROOT / "bin/check.py")], cwd=CODE_ROOT).returncode
        elif name in ("init", "ingest"):
            result = workflow.create_run(args.video, args.target, args.brief, args.id) if name == "init" else workflow.ingest(args.url, args.target, args.brief, args.id)
        elif name == "knowledge":
            result = retrieve({"workflow": "video-localization", "target_language": args.target, "tags": ["text", "timing", "ads"]})
        elif name == "demo":
            from .demo import create_demo
            result = create_demo(args.id, args.route, args.seconds)
        else:
            run = get_run(args.run)
            if name == 'pilot-compare':
                from .pilot_review import compare
                result = compare(run, args.instance, args.video, args.base, args.base_limit)
            elif name == 'work-packet':
                from .work_packet import build
                result = build(run, args.stage, checkpoint=args.checkpoint, since=args.since)
            elif name == 'repair-preflight':
                from .repair import preflight
                result = preflight(run, detect_cuts=True)
            elif name == 'repair-run':
                from .repair import execute
                result = execute(run, args.recipe, args.probe, args.extension_reason)
            elif name == 'repair-reconcile':
                from .repair import reconcile
                result = reconcile(run, args.reason)
            elif name == 'run-prune':
                result = retention.prune(run, ROOT, args.execute, args.expect)
            elif name == 'run-prune-versions':
                result = retention.prune_versions(run, args.spec, ROOT, args.execute, args.expect)
            elif name == 'asr':
                from .asr import transcribe
                result = transcribe(run, args.audio, args.model, args.download, not args.no_vad, args.language)
            elif name == 'codex-packet':
                from .codex_visual import packet
                result = packet(run, args.stage, args.spec, root=ROOT, context_references=args.context_references)
            elif name == 'codex-result':
                from .codex_visual import record
                result = record(run, args.packet, args.report, root=ROOT)
            elif name == 'audio-mix':
                from .local_audio import mix
                result = mix(run)
            elif name == 'local-tts':
                from .local_tts import generate
                result = generate(run, args.spec)
            elif name == 'close-failure':
                from .failure_closure import close
                result = close(run, args.spec)
            elif name == 'visual-evidence':
                from .visual_audit import generate
                result = generate(run, args.stage, args.shot, reuse_decode=not args.no_decode_cache)
            elif name == 'visual-review':
                from .visual_audit import review as visual_review
                result = visual_review(run, args.manifest, args.observation)
            elif name == 'visual-notes':
                from .visual_notes import submit
                result = submit(run, args.manifest, args.notes)
            elif name == 'visual-pages':
                from .visual_notes import pages
                result = pages(run, args.manifest, args.instance, args.max_height,
                               args.layer, args.after_frame, args.limit, args.columns)
            elif name == 'visual-release-neutral':
                from .visual_audit import release_neutral
                result = release_neutral(run, args.shot)
            elif name == 'budget-bind':
                from .budgets import bind
                result = bind(run, get_run(args.parent_run) if args.parent_run else None)
            elif name == 'reuse-neutral':
                from .reuse import neutral
                result = neutral(run, get_run(args.from_run), args.source_shot, args.target_shot)
            elif name == 'production':
                from .production import advance
                result = advance(run, args.deliver, args.force_render)
            elif name == 'improvement-record':
                from .improvement import record
                result = record(run, args.spec)
            elif name == 'timing':
                from .timing import report
                result = report([run])
            elif name == 'tts-packet':
                from .production import tts_packet
                voices = read_json(inside(run, args.fallback_voices)) if args.fallback_voices else None
                result = tts_packet(run, args.voice, args.estimate, args.speech_ids, voices)
            elif name == 'fast-register':
                from .fast_delivery import register
                result = register(run, args.recipe)
            elif name == 'text-timing':
                from .text_timing import diagnose
                result = diagnose(run)
            elif name == 'style-layer':
                from .style_layers import render
                result = render(run, args.spec, args.apply)
            elif name == 'maintain':
                from .maintenance import maintain
                result = maintain(run, close=args.close)
            elif name == 'scratch-register':
                from .maintenance import register
                result = register(run, args.path, args.reason)
            elif name == 'finalize':
                from .finalization import finish
                result = finish(run, args.spec)
            elif name == 'compose-best':
                from .finalization import compose
                result = compose(run)
            elif name == "source-save":
                result = source_state.save(run, ROOT)
            elif name == "run-preserve":
                result = retention.preserve(run, ROOT)
            elif name == "run-delete":
                result = retention.delete(run, ROOT, args.execute, args.expect)
            elif name in ("audio-task", "model-task"):
                from . import model_tasks
                result = model_tasks.submit(run, args.packet, retry_failed=args.retry_failed,
                                            retry_upload=args.retry_upload) if args.execute else model_tasks.packet(run, args.packet)
                if args.execute and result.get('tts_fallback') and not (args.retry_failed or args.retry_upload):
                    from .tts_recovery import advance_tts_fallback
                    result = advance_tts_fallback(run, result)
            elif name == "tts-fallback":
                from .tts_recovery import prepare_tts_fallback
                failed_run = inside(run.parent, args.failed_run) if args.failed_run else None
                result = prepare_tts_fallback(run, args.packet, args.failed_job, failed_run=failed_run,
                                              speech_ids=args.speech_id, elevenlabs_voices=args.voice,
                                              combine=args.combine)
            elif name == "archive":
                result = library.export(run, root=ROOT)
            elif name == "captions":
                result = captions.apply_alignment(run, args.alignment, args.apply)
            elif name == "caption-check":
                capture_path = run / "review/capture.json"
                candidate = read_json(run / "outputs/candidate.json")
                require(file_hash(inside(run, candidate["path"])) == candidate["sha256"], "Caption check candidate video changed")
                result = captions.evaluate(run, candidate,
                    read_json(run / "analysis/inventory.json"), read_json(capture_path) if capture_path.exists() else {},
                    read_json(ROOT / "config/quality.json")["caption_sync"], read_json(run / "plan.json"))
            elif name == "analyze":
                result = workflow.analyze(run)
            elif name == "audio-transcribe":
                from .audio_transcription import submit
                require(args.execute, "audio-transcribe is a paid model request; pass --execute explicitly")
                result = submit(run, candidate=args.candidate, retry_failed=args.retry_failed)
            elif name == "audio-analyze":
                require(args.execute, "audio-analyze is a paid model request; pass --execute explicitly")
                if (args.candidate and not args.model and not args.transcribe_only and not args.voice_review
                        and not args.retry_upload and not args.retry_authorization and not args.model_authorization):
                    from .audio_review_outage import review_with_fallback
                    result = review_with_fallback(run)
                else:
                    result = workflow.analyze_audio(run, candidate=args.candidate, model=args.model,
                                                transcribe_only=args.transcribe_only,voice_review=args.voice_review,
                                                retry_upload=args.retry_upload,
                                                retry_authorization=({'path': args.retry_authorization,
                                                    'sha256': file_hash(inside(run, args.retry_authorization))}
                                                    if args.retry_authorization else None),
                                                model_authorization=({'path': args.model_authorization,
                                                    'sha256': file_hash(inside(run, args.model_authorization))}
                                                    if args.model_authorization else None))
            elif name == "plan":
                result = workflow.build_plan(run, args.experiment)
            elif name in ("packet", "submit"):
                result = workflow.submit(run, args.segment, retry_failed=args.retry_failed) if name == "submit" and args.execute else workflow.prepare_packet(run, args.segment)
            elif name == "poll":
                if len(args.jobs) == 1:
                    result = workflow.poll(run, args.jobs[0], args.wait, auto_tts_fallback=not args.read_only)
                else:
                    require(args.wait == 0, 'Batch polling requires --wait 0')
                    result = workflow.poll_batch(run, args.jobs, auto_tts_fallback=not args.read_only)
            elif name == "render":
                result = workflow.render(run)
            elif name == "capture":
                result = capture(run)
            elif name == "quality":
                result = workflow.quality(run)
            elif name == "deliver":
                result = workflow.deliver(run)
            elif name == "reflect":
                result = reflect(run)
            elif name == "context":
                from .batches import authorization, binding
                from .knowledge_advisories import retrieve as advisory_retrieve
                from .knowledge import related_source_references
                source_sha256 = file_hash(workflow.source_path(run))
                inventory_path = run / "analysis/inventory.json"
                inventory = read_json(inventory_path) if inventory_path.exists() else {"source_sha256": source_sha256}
                request = read_json(run / "inputs/request.json")
                ocr_path = run / 'analysis/ocr-summary.json'
                ocr_candidates = None
                if ocr_path.exists():
                    summary = read_json(ocr_path)
                    require(summary['source_sha256'] == source_sha256, 'OCR summary source mismatch')
                    ocr_candidates = {'path': 'analysis/ocr-summary.json', 'complete': summary.get('complete'),
                        'tracks': len(summary['candidate_tracks']), 'low_confidence_tracks': summary['low_confidence_tracks'],
                        'instructions': 'Historical evidence only. Codex must inspect actual images; candidate times do not establish exact boundaries.'}
                result = {"entry": "AGENTS.md", "request": read_json(run / "inputs/request.json"),
                          'historical_ocr_candidates': ocr_candidates,
                          'visual_executor': {'provider': 'codex', 'entry': 'codex-packet',
                                              'result_entry': 'codex-result', 'automatic_pass': False},
                          'model_routing': routing_policy(ROOT),
                          "kie_authorization": authorization(ROOT),
                          "batch_ledger": str(binding(run)) if binding(run) else None,
                          "inventory": "analysis/inventory.json", "model_policy": read_json(ROOT / 'config/model-policy.json') if (ROOT / 'config/model-policy.json').exists() else {},
                          "knowledge_context": context_for(request, inventory), "knowledge": retrieve(context_for(request, inventory)),
                          "source_references": source_references(context_for(request, inventory), root=ROOT),
                          "related_source_references": related_source_references(context_for(request, inventory), root=ROOT),
                          "knowledge_advisories": advisory_retrieve(context_for(request, inventory), ROOT),
                          "source_snapshots": source_state.find(source_sha256, ROOT),
                          "reusable_packages": library.find(source_sha256, root=ROOT),
                          "instructions": "Read matched knowledge files, inspect evidence, decide and record; credentials are loaded only by the executor"}
            elif name == "status":
                result = status(run)
            elif name == "blind":
                result = blind.freeze(run, args.candidates) if args.action == "freeze" else blind.verify(run) if args.action == "verify" else blind.reveal(run)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        if name in ('model-task', 'audio-task') and result.get('tts_fallback'):
            takes = result.get('automatic_tts_fallback', [])
            return 0 if takes and all(take['state'] in ('submitted', 'waiting', 'queuing', 'generating', 'success')
                                     for take in takes) else 2
        if name in ('production', 'batch-run') and result.get('state') in ('needs_inventory', 'needs_review', 'needs_attention'):
            return 2
        return 2 if name in ("quality", "caption-check") and result["decision"] not in ("pass", "not_applicable") else 0
    except (WorkflowError, KeyError, TypeError, ValueError, OSError) as exc:
        # No raw requests, headers, credentials or signed result URLs in CLI errors.
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

