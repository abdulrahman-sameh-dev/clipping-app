# AGENTS.md

Rules for any AI agent (Instinct, OpenCode, Cursor, Codex, or a human acting on AI advice) working on this repo.
Read this file before you change anything. If a rule blocks what you were asked to do, say so and stop; do not
work around it quietly.

The project turns long videos into short vertical clips with Arabic captions, renders them with ffmpeg, and
publishes them to YouTube (and Facebook Reels) on a schedule. Everything runs locally; nothing is hosted.

## 0. How to work here

- Architecture first, code last. For anything bigger than a bug fix: requirements, then options and trade-offs,
  then phases, then code. Do not start writing files before the plan is agreed.
- `main` is the owner's. Work on a branch, one topic per branch, and merge only when he says merge.
- Run the tests for what you touched. A red test is a stop, not a note.
- Never change a default (framing, quality, captions, publishing, cadence) without the before/after check in §2.
- Keep the diff small and explain every changed default in the commit message.

## 1. Framing: default is crop, blur stays selectable

Decision by the owner (Dec 1, 2026): the default for vertical output is **crop**, and the user can still choose
another fit at extraction time. The owner chose blur by hand in the UI for earlier clips, so the look difference
was a choice, not a bug.

- The default for a vertical clip (1080x1920) made from a landscape source is **crop**: fill the frame with
  `scale=...:force_original_aspect_ratio=increase,crop=W:H`. The subject fills the screen.
- `fit=blur` (blurred duplicate behind a centred video) and `fit=pad` (black bars) must stay **selectable at
  extraction time** in the web UI, `clipping-ai render-clips` and the HTTP API. Never remove them.
- Nothing may switch the fit silently. The effective fit is the explicit request value, otherwise `default_fit`
  in `config/clips.json`. Today `auto_vertical_fit: true` + `vertical_landscape_fit: "blur"` overrides
  `default_fit: "crop"` when a request omits `fit`. Aligning the code and config with this rule is a separate,
  planned change (see section 0), not part of this file.
- Every entry point must give the same look for the same input. A request that omits `fit` falls back to
  `default_fit` everywhere.
- Guard with a test: render a 16:9 source to vertical with no explicit fit through each entry point and assert
  the filter graph contains `crop=`; with `fit=blur` it contains `boxblur`.

Why crop: vertical clips look cleaner and less template-like when the subject fills the frame. This is a
judgement, not a proven fact. If views and retention data say otherwise, change the default and record it.

## 2. Verify the output with your eyes before it ships

- Render at least one frame (`ffmpeg -ss 1 -i out.mp4 -frames:v 1 frame.png`) and look at it. Confirm the
  subject fills the frame, the caption is inside the safe area, and there is no unintended letterboxing.
- `ffprobe` the file: 1080x1920, the configured fps, h264 + aac, faststart.
- No clip goes public without that check. Uploads stay private-first with a scheduled publish time, as today.
- Any change to `clips/renderer.py`, `clips/config.py`, `clips/editing.py`, `composition/*` or
  `config/clips.json` needs a before/after frame in the commit message or PR.

## 3. Code defaults and config must agree

- `ClipConfig` in `clips/config.py` and `config/clips.json` must hold the same values. When they disagree the
  config wins at runtime and the code default becomes a lie that nobody reads.
- `config/local/clips.json` overrides `config/clips.json` and is gitignored. When the output does not match the
  repo config, check the local file before touching code.
- Never add a second place where a default is decided. One key, one owner.

## 4. Metadata

- Generated titles, descriptions and hashtags are drafts. A human sees them before a clip is published until a
  review screen exists in the UI.
- No transliterated or mixed-script garbage (`عمoli`, `الفجر_في_grouping`), no hashtag soup (max 4, all real
  Arabic terms), no English template text in an Arabic description.
- Two clips never share a title. No near-duplicate titles for parts of the same series; number them.

## 5. Publishing cadence

- At most 2 uploads per day per channel.
- Never publish two parts of the same series on the same day.
- Never publish the same moment twice, even with a different title.
- Respect the existing guards: private by default, quota-aware batches, one post per clip.

## 6. Extraction (highlight discovery)

- Keep the stages separable and deterministic-first: `highlights/candidates.py` and `signals.py` propose,
  `semantic.py` expands and merges, `classification.py` gates, `llm.py` refines, `multipass.py` plans windows.
- Any change to candidate generation must be scored on the fixtures in `clipping_ai/evaluation/` and the metric
  delta reported. "It feels better" is not a result.
- Do not widen `max_clip_seconds`, `limit` or the multipass window silently.

## 7. UI

- Everything must be doable from the UI, not only the terminal. If a feature lands in the CLI only, it is half
  done.
- Stay on the existing stack: FastAPI + vanilla JS (`frontend/index.html`, `js/app.js` routes, `js/api.js`,
  `js/ui.js`, `js/i18n.js`). No new framework, no build step.
- Every user-visible string goes into `js/i18n.js` in both English and Arabic.
- Long files are the risk: `app.js` is already ~4k lines. New screens go into their own module and are mounted
  from `renderRoute()`, not appended to `app.js`.

## 8. After publishing

- Pull views and retention after 24-48 hours and record a verdict.
- A change to look, format, captions or cadence is an experiment: compare it against the previous format on the
  same channel, and only then keep or revert it.

## 9. Known traps

- `auto_vertical_fit` / `vertical_landscape_fit` (`clips/config.py`, `clips/service.py::_fit_for_format`):
  overrides `default_fit` for landscape sources rendered to vertical when a request omits `fit`.
- The web UI always sends an explicit `fit`; the CLI and the API do not. Same tool, two looks.
- `config/local/clips.json` is gitignored and wins over the repo config.
- `graphify-out/` is generated output. Ignore it and never commit changes to it.

## 10. Definition of done

- [ ] Plan agreed before code (for anything larger than a bug fix).
- [ ] Branch, not `main`.
- [ ] Tests for the touched area pass.
- [ ] Framing unchanged, or changed on purpose with before/after frames.
- [ ] Rendered frame inspected by eye.
- [ ] `ffprobe` output matches the config.
- [ ] New UI strings in Arabic and English.
- [ ] Nothing published public without a human seeing the frame and the metadata.
