# Constraint Scheduling Engine

A scheduling system for a gymnastics facility. Program managers enter classes
and coaches in Google Sheets; a constraint solver assigns equipment time slots,
resolves conflicts, and writes the finished daily schedule back to the sheet.

**Why it exists:** Schedules were manually created, requiring hours of work and making the process difficult to teach to new employees. Coordinating shared equipment and room availability further complicated scheduling and increased the risk of conflicts.

![Schedule output](images/scheduler_output_example.png)
*[Generated Schedule: After the coordinator selects class types and time slots, the system generates a color-coded daily schedule showing each coach's class assignments, times, and allocated equipment.]*

**Stack:** Python · FastAPI · Google OR-Tools (CP-SAT) · Google Sheets · Apps Script · Docker · Google Cloud Run

## How it works

```
Sheets UI  →  Apps Script  →  FastAPI + OR-Tools (Cloud Run)  →  Apps Script  →  Sheets UI
 (input)      (validate,       (solve, return JSON)               (format,         (output)
               package, POST)                                      write back)
```

1. **Sheets UI:** managers enter classes and coaches. Output columns are written by the backend and are read-only.
2. **Apps Script:** validates entries and coach overlaps, packages them as JSON, and POSTs to the backend.
3. **Solver (FastAPI on Cloud Run):** builds and solves the constraint model, returns structured JSON.
4. **Formatter:** maps solver output to per-coach, per-slot labels, color-coded by equipment.

## Constraints the solver enforces

- No two classes use the same equipment or room at the same time
- Equipment blocks within a class are contiguous, with no gaps
- Young rec classes group smaller equipment together (never small-large-small)
- Competitive classes get a movable 15-minute break, never first or last, preferably near the middle

## Design decisions

- **CP-SAT:** Why: the problem is mostly hard constraints plus a few soft preferences, which CP-SAT handles well"
- **Iterative removal instead of failing:** when no feasible schedule exists, the solver removes the most conflicting class, retries, then re-adds removed classes as red-flagged blocks. A partial schedule with clear flags is more useful to a manager than an error.
- **Cloud Run:** Why: pay per request and scales to zero, which suits a tool used a few times before a season
- **Sheets as the UI:** Why: the staff already work in Sheets therefore no new tool to learn

## Status

- Sheets UI, Apps Script pipeline, output formatter: working
- Solver: under active development
- Not yet implemented: PDF schedule export
- **Known limitation:** the backend endpoint is currently unauthenticated; add IAP or an API key before production use

## Roadmap

- Competitive vault/floor priority
- Attendance sheet generation
- Lock/freeze for schedules after coaches are notified


## Deploying

`./deploy.sh` builds the Docker image, pushes it, and deploys to Cloud Run.

[Built with AI assistance (Claude) for code generation and review; architecture and constraint design are my own.]