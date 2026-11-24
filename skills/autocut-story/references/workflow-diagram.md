# Complete Orchestration & Agent-Script Interaction Diagrams

## 1. End-to-End 5-Step Orchestration Flowchart

```mermaid
flowchart TD
    START(["Input: Drama Episode Videos Directory"]) --> DOC["Pre-flight Gate: scripts/doctor.py (FFmpeg, Packages, GPU/VRAM, Disk, Sandbox, 3 Local Models)"]
    DOC -->|"ready = false (exit 1)"| SETUP[["AGENT ASSISTED SETUP: Confirm Host vs Sandbox, Resolve remediation[], Persist configs/local.yaml via --save-local"]]
    SETUP --> DOC
    DOC -->|"ready = true (exit 0)"| S1["Step 1: scripts/step1_probe.py (Discover Episodes, FFprobe, Majority Canvas)"]
    S1 --> J1[("timeline/sources.json")]

    J1 --> S2_INS["Step 2: scripts/step2_title_cover.py inspect (Check series_v1 Gate)"]
    S2_INS -->|"gate_ok = true"| S3_PREP
    S2_INS -->|"need = title"| A_TITLE[["AGENT TAKEOVER 1: Generate 3 Titles + cover_style"]]
    A_TITLE --> S2_TITLE["scripts/step2_title_cover.py commit-title (Validate + Hallucinated Surname Guard)"]
    S2_TITLE --> J2_REC[("series/record.json (series_v1)")]
    J2_REC --> S2_PREP

    S2_INS -->|"need = cover / cover_stale"| S2_PREP["scripts/step2_title_cover.py prepare-cover (Extract Ep1 Frame + Prompt Brief)"]
    S2_PREP --> J2_BRIEF[("cover_brief_id.json")]
    J2_BRIEF --> A_IMG[["AGENT TAKEOVER 2: Agent Image Model Generates 9:16 Cover"]]
    A_IMG --> S2_COM["scripts/step2_title_cover.py commit-cover (Fit 1080x1920 + Local layout_v2 Check)"]
    S2_COM -->|"deviation < 0.50 (exit 2)"| A_IMG_RETRY[["AGENT RETRY: Regenerate with stronger_prompt"]]
    A_IMG_RETRY --> S2_COM
    S2_COM -->|"deviation >= 0.50"| J2_COV[("series_cover_id.jpg + .json + record.json")]

    J2_COV --> S3_PREP["Step 3: scripts/step3_plan.py prepare-opening (Local Whisper ASR on Candidates)"]
    S3_PREP --> J3_BRIEF[("opening_brief.md + evidence_sha256")]
    J3_BRIEF --> A_OPEN[["AGENT TAKEOVER 3: Read Dialogue Brief & Pick Opening Episode"]]
    A_OPEN --> S3_COM["scripts/step3_plan.py commit-opening (Verify Evidence + playback_dp_v2 DP)"]
    S3_COM --> J3_PLAN[("selection/result.json + timeline/plan.json")]

    J3_PLAN --> S4["Step 4: scripts/step4_analyze.py (Whole Merge -> Vocal Sep -> ASR -> CAM++ Diarize -> Cut Shift -> Frame-Exact Slice)"]
    S4 --> J4[("main_new/result.json + frozen_plan.json + output_NNN/{merged.mkv, vocals/bg.wav, remapped.srt, JSONs}")]

    J4 --> S5_MIX["Step 5: scripts/step5_render.py (Derive Mix -> Render picture.mp4 & story_NNN.mp4 -> AAC Decode Peak Check)"]
    S5_MIX -->|"Clipping Detected"| S5_STEP["Auto Reduce gain_db & Re-render"]
    S5_STEP --> S5_MIX
    S5_MIX -->|"Peak Safe"| S5_SC["Generate timeline_map.json + Frame-Verified 8-Track shotcut_NNN.mlt"]
    S5_SC --> J5[("delivery/{story_NNN.mp4, series_cover.jpg, delivery_manifest.json} + batch_status.json")]
    J5 --> VIS[["VISUAL DELIVERY POPUP: Open HTML Showcase via visual-explainer / answer-me-with-html / Fallback"]]
```

---

## 2. Host Agent vs Local Scripts Sequence Diagram

```mermaid
sequenceDiagram
    participant User as "User"
    participant Agent as "Host Agent (LLM + Image Model + Visual Skill)"
    participant Scripts as "Local Skill Scripts (Doctor + Step 1-5)"
    participant LocalGPU as "Local GPU Models (Whisper / UNet / CAM++ / FFmpeg)"

    User->>Agent: "Provide episode directory & parameters"

    Note over Agent,Scripts: "Pre-flight Gate & Agent-Assisted Setup Loop"
    loop Until ready == true (exit 0)
        Agent->>Scripts: "doctor.py --work-root ... [--models-dir ...]"
        alt ready == false (exit 1)
            Scripts-->>Agent: "incomplete + execution_context + remediation[]"
            Agent->>User: "Confirm local vs sandbox / paths / install / CPU fallback"
            User-->>Agent: "Approve or supply local path"
            Agent->>Scripts: "doctor.py --ffmpeg/--models-dir/--cpu-fallback --save-local"
        else ready == true (exit 0)
            Scripts-->>Agent: "ready: true (FFmpeg, packages, GPU/VRAM, disk, 3 local models OK)"
        end
    end

    Note over Agent,Scripts: "Step 1: Probe & Canvas"
    Agent->>Scripts: "step1_probe.py --input-dir ... --work-root ..."
    Scripts->>LocalGPU: "ffprobe all episodes"
    Scripts-->>Agent: "sources.json (job_id, episode_count, canvas)"

    Note over Agent,Scripts: "Step 2: Agent Title + Agent Cover + Local layout_v2 Check"
    Agent->>Scripts: "step2_title_cover.py inspect"
    Scripts-->>Agent: "need: title"
    Agent->>Agent: "Propose 3 titles + cover_style per prompts-and-rules.md"
    Agent->>Scripts: "step2_title_cover.py commit-title"
    Scripts-->>Agent: "record.json (revision=1), next_action: prepare-cover"
    Agent->>Scripts: "step2_title_cover.py prepare-cover"
    Scripts->>LocalGPU: "ffmpeg extract Ep1 reference frame"
    Scripts-->>Agent: "cover_brief.json (reference, prompt, stronger_prompt)"
    loop Until layout_v2 deviation >= 0.50
        Agent->>Agent: "Call Agent Image Model (9:16 cover)"
        Agent->>Scripts: "step2_title_cover.py commit-cover --image ..."
        alt deviation < 0.50
            Scripts-->>Agent: "exit 2: rejected_low_deviation + stronger_prompt"
        else deviation >= 0.50
            Scripts-->>Agent: "status: ok, adopted in record.json"
        end
    end

    Note over Agent,Scripts: "Step 3: Candidate ASR + Agent Opening Selection + DP Plan"
    Agent->>Scripts: "step3_plan.py prepare-opening"
    Scripts->>LocalGPU: "faster-whisper-medium on candidate episodes (3,4,5,6)"
    Scripts-->>Agent: "opening_brief.md + evidence_sha256"
    Agent->>Agent: "Read candidate dialogues, choose best hook episode + reason"
    Agent->>Scripts: "step3_plan.py commit-opening --episode N --reason ..."
    Scripts-->>Agent: "timeline/plan.json (playback_dp_v2 outputs summary)"

    Note over Agent,Scripts: "Step 4: Whole-Series Analysis & Frame-Exact Slicing"
    Agent->>Scripts: "step4_analyze.py (resumable)"
    Scripts->>LocalGPU: "Merge whole.mkv -> vocal_remover -> Whisper ASR -> CAM++ Cluster -> Slice"
    Scripts-->>Agent: "main_new/result.json + output_NNN/{media + JSONs}"

    Note over Agent,Scripts: "Step 5: Peak-Safe Render + 8-Track Shotcut MLT + Manifest"
    Agent->>Scripts: "step5_render.py"
    Scripts->>LocalGPU: "Derive mix -> Render picture.mp4 & story_NNN.mp4 -> Decode peak check -> Build & Verify shotcut_NNN.mlt"
    Scripts-->>Agent: "delivery/delivery_manifest.json + story_NNN.mp4 + shotcut_NNN.mlt + cover"

    Note over Agent,User: "Visual Delivery Showcase (Public Skill Binding)"
    Agent->>Agent: "Invoke visual-explainer / answer-me-with-html (or standalone HTML fallback)"
    Agent->>User: "Open interactive browser delivery showcase + report MP4s, cover, 8-track MLTs, and delivery_manifest.json"
```
