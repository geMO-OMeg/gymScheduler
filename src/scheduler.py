"""
define input data,
build solver model
solve it
print the result
"""

from ortools.sat.python import cp_model
from pathlib import Path
import logging
from collections import defaultdict

#LOG_DIR = Path(__file__).resolve().parents[1] / "logs"
#LOG_DIR.mkdir(exist_ok=True)

#-----------------------------------------------------------------------
#Logging --> cloud run will automatically store printouts to terminal in Google Cloud Logging

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        #logging.FileHandler(LOG_DIR / "scheduler.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("scheduler")

MINI_ROOM_PROGRAMS = {"TOTS", "KINDER", "KINDER +", "BBYS", "TOD"}

CONDITIONING_DURATIONS = {
        "8 HR XCEL": 45,
        "10 HR XCEL": 45,
        "12 HR XCEL": 45,
        "12 HR JO": 45,
        "16 HR JO": 45,
        "9 HR JO": 30,
    }

COMPETITIVE_PROGRAMS = {
    "16 HR JO", "12 HR JO", "9 HR JO", "12 HR XCEL",
    "10 HR XCEL", "8 HR XCEL", "LAURELETTES"
}

# Cost added to objective for each step down in preference:
# if event preference is mini floor, BG floor, FR floor: 
# first choice = 0, add a penalty to BG floor and bigger penalty to FR floor
# designed to make solver prefer the lower penalty if nothing else forces substitution (second/third choice)
PREFERENCE_PENALTY_WEIGHT = 20


#Helper method to  
def to_time_str(minutes):
    h = minutes // 60
    m = minutes % 60
    return f"{h:02d}:{m:02d}"

#Helper method for attempt_solve() to identify room constraint
def get_room(equip_name):
    name = equip_name.strip().upper()
    if name.startswith("MINI"):
        return "mini_room"
    if name.startswith("FR"):
        return "fr_room"
    return "main_gym"

#Helper method for attempt_solve() to identify grouping constraint for young classes
def is_mini_room_program(program):
    name = program.strip().upper()
    if name.endswith(" B"):
        name = name[:-2].strip()
    return name in MINI_ROOM_PROGRAMS

#Helper method for attempt_solve() to identify competitive classes
def is_competitive_program(program):
    name = program.strip().upper()
#    logger.debug("is_competitive check: input='%s' | cleaned='%s' | result=%s",
#                 program, name, name in COMPETITIVE_PROGRAMS)
    return program.strip().upper() in COMPETITIVE_PROGRAMS


# ── Equipment substitution: event_map normalization ─────────────────────────

def _normalize_apparatus_map(events):
    """
    Normalizes an event_map 'events' entry into apparatus -> [equipment
    options ordered by preference, most preferred first].

    Supports two input shapes:
      - New format: a dict, e.g.
            {"bars": ["MINI BARS", "BARS"], "floor": ["MINI FLOOR", "BIG FLOOR"]}
        Each apparatus maps to a list of acceptable equipment, in preference
        order. The solver will pick one per class; it will only fall back to
        a later option when the preferred one is unavailable.
      - Legacy format: a flat list, e.g. ["FLOOR", "MINI BEAM", "MINI BAR"]
        Each equipment item becomes its own single-option apparatus slot —
        i.e. no substitution is possible, matching the old rigid behavior.
        This keeps any program not yet migrated in the event_map sheet
        working exactly as before.

    Args:
        events: either a dict (new format) or a list (legacy format)

    Returns:
        dict: apparatus name -> list of equipment option names
    """
    if isinstance(events, dict):
        return {
            apparatus: (options if isinstance(options, list) else [options])
            for apparatus, options in events.items()
        }
    # Legacy flat list — one apparatus slot per equipment, no substitution
    return {f"slot_{i}": [equip] for i, equip in enumerate(events)}


def run_scheduler(day, classes, event_map):
    logger.debug("run_scheduler called: day=%s, %d classes", day, len(classes))

    for c in classes:
        logger.debug(f"CLASS LIST | program=%s | col=%s | start=%s | warmup=%d | block=%d | cooldown=%d | conditioning=%s",
                     c["program"], c["print_col"], to_time_str(c["start_minutes"]),
                     c["warmup_time"], c["block_time"], c["cooldown_time"],
                     c.get("conditioning", False)
        )

    program_equipment = {
        entry["program"].strip().upper(): _normalize_apparatus_map(entry["events"])
        for entry in event_map
    }
    #logger.debug("program_equipment loaded: %s", list(program_equipment.keys()))

    remaining = list(classes)
    flagged = []

    while remaining:
        # Pass 1: full constraints including rooms
        result = attempt_solve(remaining, program_equipment, apply_room=True)

        if result["status"] == "ok":
            if flagged:
                result = add_flagged_classes(result, flagged, program_equipment)
                conflict_msgs = []
                for coach in result["coaches"]:
                    for block in coach["blocks"]:
                        if block.get("conflict") and block.get("conflict_with"):
                            msg = (
                                f"{block['program']} (col {coach['print_col']}): "
                                f"{block['label']} conflicts with {block['conflict_with']}"
                            )
                            if msg not in conflict_msgs:
                                conflict_msgs.append(msg)
                reason_messages = {
                    "mini_room_capacity": "mini room capacity exceeded.  Cannot schedule simultaneously with another mini room class",
                    "fr_room_capacity": "FR room capacity exceeded. Cannot schedule simultaneously with another FR room class",
                    "equipment_conflict": "equipment conflict"
                }
               
                flagged_msgs = [
                    f"{c['program']} (col {c['print_col']}) at {c['requested_time']} could not be scheduled — "
                    f"{reason_messages.get(c.get('conflict_reason', 'equipment_conflict'), 'equipment_conflict')}"
                    for c in flagged
                ]
                result["conflicts"] = conflict_msgs + flagged_msgs if conflict_msgs else flagged_msgs
            return result

        # Infeasible — find and remove most conflicting class
        problem_class = find_most_conflicting(remaining, program_equipment)
       
        logger.warning(
            "Removing conflicting class: %s col %s | reason: %s",
            problem_class["program"], problem_class["print_col"],
            problem_class["conflict_reason"]
        )
        flagged.append(problem_class)
        remaining = [c for c in remaining if c != problem_class]

    # Nothing could be solved at all
    return {
        "status": "infeasible",
        "coaches": [],
        "conflicts": [
            f"{c['program']} (col {c['print_col']}) at {c['requested_time']} could not be scheduled"
            for c in flagged
        ]
    }



def find_most_conflicting(classes, program_equipment):
    """
    Heuristic for picking which class to remove when the model is
    infeasible even with equipment substitution available. Uses the union
    of all possible equipment options per program (across every apparatus)
    to estimate potential sharing conflicts, and the number of apparatus
    slots (not equipment options) to estimate each class's time window.
    """
    conflict_counts = {}

    for i, a in enumerate(classes):
        prog_a = a["program"].strip().upper()
        apparatus_a = program_equipment.get(prog_a, {})
        equip_a = set(e for options in apparatus_a.values() for e in options)
        n_a = len(apparatus_a)
        a_start = a["start_minutes"] + a["warmup_time"]
        a_end = a_start + a["block_time"] * n_a
        count = 0

        for j, b in enumerate(classes):
            if i == j:
                continue
            prog_b = b["program"].strip().upper()
            apparatus_b = program_equipment.get(prog_b, {})
            equip_b = set(e for options in apparatus_b.values() for e in options)
            shared = equip_a & equip_b
            if not shared:
                continue
            n_b = len(apparatus_b)
            b_start = b["start_minutes"] + b["warmup_time"]
            b_end = b_start + b["block_time"] * n_b
            if a_start < b_end and b_start < a_end:
                count += 1

        # Use window size as tiebreaker — smaller window = more constrained
        window_size = a_end - a_start
        conflict_counts[i] = (count, -window_size)

    # Return class with highest conflict count, smallest window as tiebreaker
    most_conflicting_index = max(conflict_counts, key=lambda i: conflict_counts[i])

    return classes[most_conflicting_index]






def add_flagged_classes(result, flagged, program_equipment):
    """
    Renders classes that could not be scheduled at all, marking conflicting
    blocks red. Flagged classes are shown using their preferred (first
    listed) equipment option per apparatus — substitution is not attempted
    for classes that already failed to schedule; they're surfaced as-is so
    the manager can see and resolve the conflict manually.
    """
    coaches = {c["print_col"]: c for c in result["coaches"]}

    # Build a map of already-scheduled equipment usage: equip -> list of (start_min, end_min, program, print_col)
    scheduled_usage = {}
    for coach in result["coaches"]:
        for block in coach["blocks"]:
            if block["label"] in ("WARM UP", "COOL DOWN", "BREAK", "CONDITIONING"):
                continue
            t_min = int(block["time"].split(":")[0]) * 60 + int(block["time"].split(":")[1])
            equip = block["label"]
            scheduled_usage.setdefault(equip, []).append((t_min, t_min + 5, block["program"], coach["print_col"]))

    for entry in flagged:
        print_col = entry["print_col"]
        program = entry["program"].strip().upper()
        apparatus_map = program_equipment.get(program, {})
        equipment_list = [options[0] for options in apparatus_map.values()]
        start_minutes = entry["start_minutes"]
        warmup_time = entry["warmup_time"]
        block_time = entry["block_time"]
        cooldown_time = entry["cooldown_time"]

        if print_col not in coaches:
            coaches[print_col] = {"print_col": print_col, "blocks": []}

        cursor = start_minutes

        # Warmup — never flagged
        if warmup_time > 0:
            for t in range(cursor, cursor + warmup_time, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "WARM UP",
                    "program": entry["program"],
                    "conflict": False
                })
            cursor += warmup_time

        # Equipment blocks — check actual overlaps with scheduled classes
        for equip in equipment_list:
            block_start = cursor
            block_end = cursor + block_time

            # Check if this equipment has any overlap with already-scheduled usage
            usages = scheduled_usage.get(equip, [])
            overlapping = [
                (prog, col) for (s, e, prog, col) in usages
                if block_start < e and s < block_end
            ]
           
            # Also check for room conflicts (FR room capacity)
            room_conflict = False
            room = get_room(equip)
            if room == "fr_room":
                # Check if any other class is using FR room at this time
                for coach in result["coaches"]:
                    for block in coach["blocks"]:
                        if block["label"] in ("WARM UP", "COOL DOWN", "BREAK", "CONDITIONING"):
                            continue
                        if get_room(block["label"]) != "fr_room":
                            continue
                        if block.get("conflict", False):
                            continue
                        t_min = int(block["time"].split(":")[0]) * 60 + int(block["time"].split(":")[1])
                        if block_start < t_min + 5 and t_min < block_end:
                            # This block is in the FR room and overlaps
                            room_conflict = True
                            overlapping.append((block["program"], coach["print_col"]))
                            break
                    if room_conflict:
                        break

            is_conflict = len(overlapping) > 0
            conflicting_with = overlapping[0][0] if overlapping else None

            for t in range(block_start, block_end, 5):
                block = {
                    "time": to_time_str(t),
                    "label": equip,
                    "program": entry["program"],
                    "conflict": is_conflict
                }
                if conflicting_with:
                    block["conflict_with"] = conflicting_with
                coaches[print_col]["blocks"].append(block)
            cursor += block_time

        # Cooldown — never flagged
        if cooldown_time > 0:
            for t in range(cursor, cursor + cooldown_time, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "COOL DOWN",
                    "program": entry["program"],
                    "conflict": False
                })

    for print_col, coach_data in coaches.items():
        coach_data["blocks"].sort(key=lambda b: int(b["time"].replace(":", "")))

    result["coaches"] = list(coaches.values())

    logger.debug("FLAGGED CLASSSES RENDERED: %s", [c["program"] for c in flagged])
    for coach in coaches.values():
        for block in coach["blocks"]:
            if block.get("conflict"):
                logger.debug("CONFLICT BLOCK: %s %s %s", block["time"], block["label"], block.get("conflict_with"))

    return result





def attempt_solve(classes, program_equipment, apply_room=True):
    """
    Builds and solves the CP-SAT model for a single day schedule.
   
    Args:
        classes: list of class dicts from Apps Script payload
        program_equipment: dict mapping program name -> apparatus map
            (apparatus -> ordered list of acceptable equipment options)
   
    Returns:
        dict with status, coaches, and optional conflicts
    """
    model = cp_model.CpModel()
    equip_intervals = []
    equip_usage = {}
    room_usage = {}
    bg_floor_usage = {"restricted_comp": [], "shared_comp": [], "rec": []}
    class_usage_list = {}
    break_deviations = []
    priority_deviations = []
    preference_penalties = []

    for entry in classes:
        program = entry["program"].strip().upper()
        print_col = entry["print_col"]
        start_minutes = entry["start_minutes"]
        warmup_time = entry["warmup_time"]
        block_time = entry["block_time"]
        cooldown_time = entry["cooldown_time"]
        requested_time = entry["requested_time"]

        apparatus_map = program_equipment.get(program, {})
        if not apparatus_map:
            logger.warning("No equipment found for program: %s", program)
            continue

        logger.debug(
            "ENTRY | program=%s | print_col=%s | start_minutes=%d (%s) | warmup=%d | block=%d | cooldown=%d",
            program, print_col, start_minutes, to_time_str(start_minutes),
            warmup_time, block_time, cooldown_time
        )

        n = len(apparatus_map)
        window_start = start_minutes + warmup_time
        break_duration = 15 if is_competitive_program(program) else 0
        conditioning_flag = entry.get("conditioning", False)
        conditioning_duration = CONDITIONING_DURATIONS.get(program, 0) if conditioning_flag else 0

        logger.debug(
            "CONDITIONING | %s | flag=%s | duration=%d",
            program, conditioning_flag, conditioning_duration
        )

        window_end = window_start + (block_time * n) + break_duration + conditioning_duration

        class_key = (program, print_col, requested_time)
        class_usage_list[class_key] = {
            "warmup_end": window_start,
            "window_end": window_end,
            "block_time": block_time,
            "items": []
        }

        # Build interval variables for each apparatus slot (with per-option
        # substitution intervals underneath)
        _build_equipment_intervals(
            model, entry, program, print_col, requested_time,
            apparatus_map, block_time, window_start, window_end,
            equip_usage, room_usage, bg_floor_usage,
            class_usage_list, class_key, equip_intervals,
            preference_penalties
        )

        # Per-class constraints
        _apply_grouping_constraint(
            model, program, print_col,
            class_usage_list, class_key, window_start, window_end
        )

        _apply_break_constraint(
            model, program, print_col,
            block_time, n, window_start, window_end,
            class_usage_list, class_key,
            break_deviations, priority_deviations
        )

        _apply_conditioning_constraint(
            model, program, print_col,
            block_time, n, window_start, window_end,
            conditioning_duration,
            class_usage_list, class_key
        )

    # Cross-class constraints
    _apply_equipment_conflict_constraints(model, equip_usage)

    logger.debug("=== EQUIPMENT USAGE SUMMARY ===")
    for equip, intervals in equip_usage.items():
        logger.debug(" %s: %d intervals", equip, len(intervals))

    logger.debug("=== ROOM USAGE SUMMARY ===")
    for room, intervals in room_usage.items():
        logger.debug(" %s: %d intervals", room, len(intervals))

    if apply_room: 
        _apply_room_constraints(model, room_usage)
    
    _apply_bg_floor_sharing_constraints(model, bg_floor_usage)

    # Intra-class constraints
    _apply_intra_class_constraints(model, class_usage_list)

    # Objective
    _apply_objective(model, break_deviations, priority_deviations,
                     preference_penalties)

    return solve_model(model, equip_intervals, class_usage_list)


# ── Detect Room ──────────────────────────────────────────────────────────

def detect_room_conflicts(result, program_equipment):
    """
    After a no-room-constraint solve, detect which blocks are in the same 
    room at overlapping times and tag them as conflicts.
    Returns list of conflict message strings and mutates blocks in place
    """
    #Build a flat list of all placed blocks with their room
    placed = []
    for coach in result["coaches"]:
        for block in coach["blocks"]:
            if block["label"] in ("WARM UP", "COOL DOWN", "BREAK", "CONDITIONING"):
                continue
            room = get_room(block["label"])
            if room == "main_gym":
                continue
            h, m = block["time"].split(":")
            t = int(h) * 60 + int(m)
            placed.append({
                "time": t,
                "room": room,
                "label": block["label"],
                "program": block["program"],
                "print_col": coach["print_col"],
                "block": block  #mutate conflict flag
            })

    conflict_msgs = []

    for i, a in enumerate(placed):
        for j, b in enumerate(placed):
            if i >= j:
                continue
            if a["room"] != b["room"]:
                continue
            # Each block is 5min
            if a["time"] < b["time"] + 5 and b["time"] < a["time"] + 5:
                #room overlap detected
                a["block"]["conflict"] = True
                a["block"]["conflict_with"] = b["program"]
                b["block"]["conflict"] = True
                a["block"]["conflict_with"] = a["program"]

                msg = (
                    f"{a['program']} (col {a['print_col']}) and "
                    f"{b['program']} (col {b['print_col']}): "
                    f"{a['room'].replace('_', ' ')} overlap at {to_time_str(a['time'])}"
                )
                if msg not in conflict_msgs:
                    conflict_msgs.append(msg)

    return conflict_msgs

# ── Interval building ──────────────────────────────────────────────────────────

def _build_equipment_intervals(
    model, entry, program, print_col, requested_time,
    apparatus_map, block_time, window_start, window_end,
    equip_usage, room_usage, bg_floor_usage,
    class_usage_list, class_key, equip_intervals,
    preference_penalties
):
    """
    Creates CP-SAT interval variables for each apparatus slot in a class.

    Each apparatus (e.g. "bars", "floor", "vault") may have more than one
    acceptable equipment option, ordered by preference (most preferred
    first). One OPTIONAL interval is created per (apparatus, option) pair,
    gated by a presence literal; an exactly-one constraint over the
    presence literals for that apparatus lets the solver pick which
    equipment satisfies the slot. A single always-present "chosen" interval
    per apparatus (its start/end tied to whichever option gets selected via
    reification) is also created, so the rest of the per-class logic
    (grouping, break, conditioning, intra-class no-overlap) keeps working
    with exactly one interval per apparatus slot, same shape as before.

    Args:
        model: CP-SAT model
        entry: raw class dict from payload
        program: uppercase program name
        print_col: coach column letter
        requested_time: time string from Apps Script
        apparatus_map: dict apparatus -> ordered list of equipment options
        block_time: duration in minutes per equipment block
        window_start: earliest start minute for equipment blocks
        window_end: latest end minute for equipment blocks
        equip_usage: dict mapping equipment name -> list of optional intervals
        room_usage: dict mapping room name -> list of optional intervals
        bg_floor_usage: dict with restricted_comp/shared_comp/rec interval lists
        class_usage_list: dict mapping class_key -> class data
        class_key: tuple (program, print_col, requested_time)
        equip_intervals: flat list of one entry per apparatus slot per class,
            used later (post-solve) to resolve which equipment was chosen
            and render output

    Returns:
        None — mutates all passed dicts/lists in place
    """
    duration = block_time

    if window_end - duration < window_start:
        logger.warning(
            "Window too small for %s | window_start=%d window_end=%d duration=%d",
            program, window_start, window_end, duration
        )
        return

    for apparatus, options in apparatus_map.items():
        presence_lits = []
        mini_presence = []
        bg_floor_possible = False
        option_records = []  # (presence_var, equip_name, start_var, end_var)

        for opt_idx, equip in enumerate(options):
            presence = model.new_bool_var(
                f"choice_{program}_{print_col}_{apparatus}_{opt_idx}_{equip}"
            )
            start_var = model.new_int_var(
                window_start, window_end - duration,
                f"start_{program}_{print_col}_{apparatus}_{opt_idx}"
            )
            end_var = model.new_int_var(
                window_start + duration, window_end,
                f"end_{program}_{print_col}_{apparatus}_{opt_idx}"
            )
            option_interval = model.new_optional_interval_var(
                start_var, duration, end_var, presence,
                f"interval_{program}_{print_col}_{apparatus}_{opt_idx}"
            )

            equip_usage.setdefault(equip, []).append(option_interval)

            room = get_room(equip)
            room_usage.setdefault(room, []).append(option_interval)
            if room == "mini_room":
                mini_presence.append(presence)

            # BG Floor classification (only meaningful when BG FLOOR is one
            # of this apparatus slot's options)
            if equip.strip().upper() == "BG FLOOR":
                bg_floor_possible = True
                if is_competitive_program(program) and program in {"8 HR XCEL", "LAURELETTES"}:
                    bg_floor_usage["shared_comp"].append(option_interval)
                elif is_competitive_program(program):
                    bg_floor_usage["restricted_comp"].append(option_interval)
                else:
                    bg_floor_usage["rec"].append(option_interval)

            presence_lits.append(presence)
            option_records.append((presence, equip, start_var, end_var))

            # Preference penalty = 0 for the 1st listed equipment (preferred)
            # penalty increases for each fallback step down the list.
            if opt_idx > 0:
                preference_penalties.append(opt_idx * PREFERENCE_PENALTY_WEIGHT * presence)

        # Exactly one equipment option is used for this apparatus slot
        model.add_exactly_one(presence_lits)

        # Single always-present "chosen" interval representing whichever
        # option the solver ends up picking for this apparatus slot.
        chosen_start = model.new_int_var(
            window_start, window_end - duration,
            f"chosen_start_{program}_{print_col}_{apparatus}"
        )
        chosen_end = model.new_int_var(
            window_start + duration, window_end,
            f"chosen_end_{program}_{print_col}_{apparatus}"
        )
        for presence, equip, start_var, end_var in option_records:
            model.add(chosen_start == start_var).only_enforce_if(presence)
            model.add(chosen_end == end_var).only_enforce_if(presence)

        chosen_interval = model.new_interval_var(
            chosen_start, duration, chosen_end,
            f"chosen_interval_{program}_{print_col}_{apparatus}"
        )

        class_usage_list[class_key]["items"].append({
            "apparatus": apparatus,
            "start": chosen_start,
            "end": chosen_end,
            "interval": chosen_interval,
            "mini_presence": mini_presence,
            "all_presence": presence_lits,
            "bg_floor_possible": bg_floor_possible,
        })

        equip_intervals.append({
            "program": program,
            "print_col": print_col,
            "requested_time": requested_time,
            "start_minutes": entry["start_minutes"],
            "warmup_time": entry["warmup_time"],
            "block_time": block_time,
            "cooldown_time": entry["cooldown_time"],
            "apparatus": apparatus,
            "options": [(presence, equip) for presence, equip, _, _ in option_records],
            "start": chosen_start,
            "end": chosen_end,
        })

        logger.debug(
            "APPARATUS SLOT | %s | %s | %d option(s): %s",
            program, apparatus, len(options), options
        )

# ── Grouping constraint ────────────────────────────────────────────────────────

def _apply_grouping_constraint(
    model, program, print_col,
    class_usage_list, class_key, window_start, window_end
):
    """
    Ensures mini-room blocks and non-mini blocks stay contiguous — either
    all mini blocks first or all mini blocks last — for young rec programs.
    Valid orderings: mini-mini-large or large-mini-mini. Invalid: mini-large-mini.

    With equipment substitution, whether a given apparatus slot ends up in
    the mini room is itself a solver decision for any slot that has both
    mini and non-mini options (e.g. bars: MINI BARS vs BARS). Slots that
    can only ever resolve to one room type (e.g. tramp, or an
    always-mini/never-mini slot) are treated as fixed. A single "mini_first"
    flag per class, combined with pairwise reification over every pair of
    slots, keeps mini and non-mini blocks contiguous regardless of which
    slots actually end up mini at solve time.

    Args:
        model: CP-SAT model
        program: uppercase program name
        print_col: coach column letter
        class_usage_list: dict mapping class_key -> class data
        class_key: tuple (program, print_col, requested_time)
        window_start: earliest start minute for equipment blocks
        window_end: latest end minute for equipment blocks

    Returns:
        None — adds constraints to model in place
    """
    if not is_mini_room_program(program):
        return

    items = class_usage_list[class_key]["items"]
    if len(items) <= 1:
        return

    # Only items that could ever end up in the mini room are relevant to contiguity.  If at most 1 equipment
    # is mini, there's nothing to group so skip.  This avoids needlessly forcing a long mini equipment to be 
    # first/last which was pushing solver to dodge mini equipment altogether
    items_that_could_be_mini = [item for item in items if item["mini_presence"]]
    if len(items_that_could_be_mini) <= 1:
        return

    # Fast exit: everything is always mini so nothing to keep separate from
    if all(len(item["mini_presence"]) == len(item["all_presence"]) for item in items):
        return

    mini_vars = []
    for item in items:
        mini_presence = item["mini_presence"]
        is_mini_var = model.new_bool_var(f"is_mini_{program}_{print_col}_{item['apparatus']}")
        if not mini_presence:
            model.add(is_mini_var == 0)
        elif len(mini_presence) == len(item["all_presence"]):
            model.add(is_mini_var == 1)
        else:
            model.add(is_mini_var == sum(mini_presence))
        mini_vars.append(is_mini_var)

    mini_first = model.new_bool_var(f"mini_first_{program}_{print_col}")

    for i in range(len(items)):
        for j in range(len(items)):
            if i == j:
                continue
            item_i, mini_i = items[i], mini_vars[i]
            item_j, mini_j = items[j], mini_vars[j]

            # mixed_ij == True  iff  item_i is mini AND item_j is not mini
            mixed_ij = model.new_bool_var(
                f"mixed_{program}_{print_col}_{item_i['apparatus']}_{item_j['apparatus']}"
            )
            model.add_bool_and([mini_i, mini_j.Not()]).only_enforce_if(mixed_ij)
            model.add_bool_or([mini_i.Not(), mini_j]).only_enforce_if(mixed_ij.Not())

            # If mixed and the class is doing mini-first: i (mini) must finish before j (non-mini) starts
            model.add(item_i["end"] <= item_j["start"]).only_enforce_if([mixed_ij, mini_first])
            # If mixed and the class is doing non-mini-first: j (non-mini) must finish before i (mini) starts
            model.add(item_j["end"] <= item_i["start"]).only_enforce_if([mixed_ij, mini_first.Not()])

    logger.debug("Dynamic grouping constraint added for %s | col %s", program, print_col)


# ── Break and priority constraint ──────────────────────────────────────────────

def _apply_break_constraint(
    model, program, print_col,
    block_time, n, window_start, window_end,
    class_usage_list, class_key,
    break_deviations, priority_deviations
):
    """
    For competitive classes: adds a moveable 15-minute break interval that
    cannot overlap any equipment block, must have at least one block before
    and after it, and prefers placement near the class midpoint.
    Also adds soft preference for non-BG-Floor apparatus slots to start early.

    Args:
        model: CP-SAT model
        program: uppercase program name
        print_col: coach column letter
        block_time: duration in minutes per equipment block
        n: number of apparatus slots
        window_start: earliest start minute for equipment blocks
        window_end: latest end minute for equipment blocks
        class_usage_list: dict mapping class_key -> class data
        class_key: tuple (program, print_col, requested_time)
        break_deviations: list to accumulate break deviation variables
        priority_deviations: list to accumulate priority deviation variables

    Returns:
        None — adds constraints to model and mutates deviation lists in place
    """
    if not is_competitive_program(program):
        return

    break_duration = 15

    logger.debug(
        "COMP WINDOW | %s | window_start=%d (%s) | window_end=%d (%s) | "
        "block_time=%d | n=%d | total_blocks=%d | break=15 | available=%d",
        program, window_start, to_time_str(window_start),
        window_end, to_time_str(window_end),
        block_time, n, block_time * n,
        window_end - window_start - (block_time * n)
    )

    break_start = model.new_int_var(
        window_start,
        window_end - break_duration,
        f"break_start_{program}_{print_col}"
    )
    break_end = model.new_int_var(
        window_start + break_duration,
        window_end,
        f"break_end_{program}_{print_col}"
    )
    break_interval = model.new_interval_var(
        break_start,
        break_duration,
        break_end,
        f"break_interval_{program}_{print_col}"
    )

    items = class_usage_list[class_key]["items"]
    model.add_no_overlap([item["interval"] for item in items] + [break_interval])

    # Hard constraint 1 — at least one block before break
    model.add(break_start >= window_start + block_time)

    # Hard constraint 2 — at least one block after break
    model.add(break_end <= window_end - block_time)

    # Soft preference — break near midpoint
    midpoint = window_start + (block_time * n) // 2
    deviation = model.new_int_var(
        0,
        window_end - window_start,
        f"break_deviation_{program}_{print_col}"
    )
    model.add_abs_equality(deviation, break_start - midpoint)
    break_deviations.append(deviation)

    class_usage_list[class_key]["break"] = {
        "start": break_start,
        "end": break_end
    }

    logger.debug(
        "Break constraint added for %s | col %s | midpoint=%s",
        program, print_col, to_time_str(midpoint)
    )

    for item in items:
        if item["bg_floor_possible"]:
            continue
        prio_deviation = model.new_int_var(
            0,
            window_end - window_start,
            f"prio_dev_{program}_{print_col}_{item['apparatus']}"
        )
        model.add(prio_deviation == item["start"] - window_start)
        priority_deviations.append(prio_deviation)
        logger.debug(
            "Priority preference added for %s | %s | col %s",
            item["apparatus"], program, print_col
        )
# ── Conditioning block constaints ──────────────────────────────────────────

def _apply_conditioning_constraint(
        model, program, print_col,
        block_time, n, window_start, window_end,
        conditioning_duration,
        class_usage_list, class_key
):
    """
    For competitive classes with a conditioning block flagged by the manager:
    adds a moveable conditioning interval that cannot overlap any equipment
    block or break, must not be the first or last block, and can be used
    strategically to avoid equipment conflicts.
    Comp Valut can be shortened to accommodate conditioning if needed
    (handled separately during output. Not enforced here).

    Args:
        model: CP-SAT model
        program: uppercase program name
        print_col: coach column letter
        block_time: duration in minutes per equipment block
        n: number of equipment blocks
        window_start: earliest start minute for equipment blocks
        conditioning_duration: duration in minutes (0 if no conditioning)
        class_usage_list: dict mapping class_key: class data
        class_key: tuple (program, print_col, requested_time)

    Returns:
        None: adds constraints to model and stores conditioning data in
        class_usage_list[class_key] in place
    """
    if conditioning_duration <= 0:
        return
   
    if not is_competitive_program(program):
        logger.warning(
            "Conditioning block requested for non-competitive program %s -- skipping",
            program
        )
        return
   
    cond_start = model.new_int_var(
        window_start,
        window_end - conditioning_duration,
        f"cond_start_{program}_{print_col}"
    )
    cond_end = model.new_int_var(
        window_start + conditioning_duration,
        window_end,
        f"cond_end_{program}_{print_col}"
    )
    cond_interval = model.new_interval_var(
        cond_start,
        conditioning_duration,
        cond_end,
        f"cond_interval_{program}_{print_col}"
    )

    items = class_usage_list[class_key]["items"]

    # Conditioning cannot overlap any equipment block
    no_overlap_intervals = [item["interval"] for item in items] + [cond_interval]

    # Also cannot overlap break if present
    if "break" in class_usage_list[class_key]:
        break_info = class_usage_list[class_key]["break"]
        no_overlap_intervals.append(model.new_interval_var(
            break_info["start"],
            15,
            break_info["end"],
            f"break_ref_{program}_{print_col}"
        ))

    model.add_no_overlap(no_overlap_intervals)

    # Hard constraint 1: at least one equipment block before conditioning
    model.add(cond_start >= window_start + block_time)

    # Hard constraint 2: at least one equipment block after conditioning
    model.add(cond_end <= window_end - block_time)

    class_usage_list[class_key]["conditioning"] = {
        "start": cond_start,
        "end": cond_end,
        "duration": conditioning_duration
    }

    logger.debug(
        "Conditioning constraint added for %s | col %s | duration=%d",
        program, print_col, conditioning_duration
    )


# ── Cross-class equipment constraints ──────────────────────────────────────────

def _apply_equipment_conflict_constraints(model, equip_usage):
    """
    Prevents any two classes from using the same equipment simultaneously.
    Operates over per-option OPTIONAL intervals — an interval only actually
    constrains anything if its equipment choice was the one selected, so
    unselected fallback options simply drop out. BG Floor is excluded here
    and handled separately by _apply_bg_floor_sharing_constraints().

    Args:
        model: CP-SAT model
        equip_usage: dict mapping equipment name -> list of intervals

    Returns:
        None — adds constraints to model in place
    """
    for equip, intervals in equip_usage.items():
        if equip.strip().upper() == "BG FLOOR":
            continue
        if len(intervals) > 1:
            model.add_no_overlap(intervals)


# ── Room constraints ───────────────────────────────────────────────────────────

def _apply_room_constraints(model, room_usage):
    """
    Prevents any two classes from occupying the same room simultaneously.
    Rooms are derived from equipment name prefixes:
      MINI* -> mini_room, FR* -> fr_room, everything else -> main_gym.
    Operates over per-option OPTIONAL intervals, same as equipment
    conflicts — only the selected equipment choice actually occupies a room.

    Args:
        model: CP-SAT model
        room_usage: dict mapping room name -> list of intervals

    Returns:
        None — adds constraints to model in place
    """
    for room, intervals in room_usage.items():
        if room == "main_gym":
            continue
        if len(intervals) > 1:
            logger.debug("room no-overlap added for %s | %d intervals", room, len(intervals))
            model.add_no_overlap(intervals)


# ── BG Floor sharing constraints ───────────────────────────────────────────────

def _apply_bg_floor_sharing_constraints(model, bg_floor_usage):
    """
    Implements BG Floor sharing rules:
      - restricted_comp (all comp except 8 HR XCEL and Laurelettes)
        cannot overlap with anyone on BG Floor
      - shared_comp (8 HR XCEL and Laurelettes) cannot overlap with
        each other but CAN overlap with rec classes
      - rec classes cannot overlap with each other on BG Floor

    Args:
        model: CP-SAT model
        bg_floor_usage: dict with keys restricted_comp, shared_comp, rec
                        each mapping to a list of intervals

    Returns:
        None — adds constraints to model in place
    """
    all_bg = (
        bg_floor_usage["restricted_comp"] +
        bg_floor_usage["shared_comp"] +
        bg_floor_usage["rec"]
    )

    # restricted_comp cannot overlap with anyone
    for restricted in bg_floor_usage["restricted_comp"]:
        others = [i for i in all_bg if i != restricted]
        for other in others:
            model.add_no_overlap([restricted, other])

    # shared_comp cannot overlap with each other
    if len(bg_floor_usage["shared_comp"]) > 1:
        model.add_no_overlap(bg_floor_usage["shared_comp"])

    # rec cannot overlap with each other
    if len(bg_floor_usage["rec"]) > 1:
        model.add_no_overlap(bg_floor_usage["rec"])

    # shared_comp vs rec — overlap allowed, no constraint added


# ── Intra-class constraints ────────────────────────────────────────────────────

def _apply_intra_class_constraints(model, class_usage_list):
    """
    Enforces per-class constraints:
      - Each apparatus slot's chosen block starts after warmup ends
      - Each apparatus slot's chosen block ends before window ends
      - No two apparatus slots within the same class overlap
      - Apparatus blocks are contiguous (no gaps), with break/conditioning
        duration accounted for in competitive classes

    Args:
        model: CP-SAT model
        class_usage_list: dict mapping class_key -> class data including
            items (one per apparatus slot, each with a single always-present
            "chosen" interval), block_time, and break/conditioning info

    Returns:
        None — adds constraints to model in place
    """
    for class_key, data in class_usage_list.items():
        items = data["items"]
        warmup_end = data["warmup_end"]
        window_end = data["window_end"]

        for item in items:
            model.add(item["start"] >= warmup_end)
            model.add(item["end"] <= window_end)

        if len(items) > 1:
            model.add_no_overlap([item["interval"] for item in items])

        # One block per apparatus slot, regardless of which equipment
        # option ends up chosen for it — so total duration is just
        # block_time * number of apparatus slots.
        total_duration = data["block_time"] * len(items)

        starts = [item["start"] for item in items]
        ends = [item["end"] for item in items]

        min_start = model.new_int_var(warmup_end, window_end, f"min_start_{class_key}")
        max_end = model.new_int_var(warmup_end, window_end, f"max_end_{class_key}")

        model.add_min_equality(min_start, starts)
        model.add_max_equality(max_end, ends)

        prog_name = class_key[0]
        if is_competitive_program(prog_name) and "break" in data:
            extra = 15 # break time
            if "conditioning" in data:
                extra += data["conditioning"]["duration"]
            model.add(max_end - min_start == total_duration + extra)
            break_info = data["break"]
            model.add(break_info["start"] >= min_start)
            model.add(break_info["end"] <= max_end)
            if "conditioning" in data:
                cond_info = data["conditioning"]
                model.add(cond_info["start"] >= min_start)
                model.add(cond_info["end"] <= max_end)
        else:
            model.add(max_end - min_start == total_duration)


# ── Objective ──────────────────────────────────────────────────────────────────

def _apply_objective(model, break_deviations, priority_deviations,
                     preference_penalties=None):
    """
    Sets the solver objective to minimize the weighted sum of:
      - Break displacement from class midpoint (weight 1)
      - Priority equipment (non-BG-Floor apparatus slots) displacement
        from window start (weight 1)
      - preference_penalties: cost for using a second or third equipment 
        option (see PREFERENCE_PENALTY_WEIGHT)

    Args:
        model: CP-SAT model
        break_deviations: list of deviation int vars for break placement
        priority_deviations: list of deviation int vars for priority equipment
        preference_penalties: list of linear terms (weight * presence literal) 
            for non-preferred equipment choices

    Returns:
        None — sets model objective in place
    """
    all_deviations = []
    if break_deviations:
        all_deviations.extend(break_deviations)
    if priority_deviations:
        all_deviations.extend([1 * d for d in priority_deviations])
    if preference_penalties:
        all_deviations.extend(preference_penalties)
    if all_deviations:
        model.minimize(sum(all_deviations))



def build_unresolved_schedule(equip_intervals):
    """
    Builds a raw, un-solved fallback schedule (used when the CP-SAT solve
    itself comes back infeasible/unknown, distinct from the flagged-class
    removal loop in run_scheduler). Since no solving happened, each
    apparatus slot is shown with its preferred (first-listed) equipment
    option, with overlaps flagged as conflicts.
    """

    # Group by class
    class_groups = defaultdict(list)
    for entry in equip_intervals:
        class_key = (entry["print_col"], entry["requested_time"], entry["program"])
        class_groups[class_key].append(entry)

    # Build schedule using requested start times — no solving
    coaches = {}
    equipment_time_usage = defaultdict(list)  # equip -> list of (start, end, program, print_col)

    sorted_classes = sorted(
        class_groups.items(),
        key=lambda x: (x[0][0], x[0][1])
    )

    for (print_col, requested_time, program), entries in sorted_classes:
        if print_col not in coaches:
            coaches[print_col] = {"print_col": print_col, "blocks": []}

        first_entry = entries[0]
        warmup_start = first_entry["start_minutes"]
        warmup_end = warmup_start + first_entry["warmup_time"]
        cursor = warmup_end

        # Add warmup
        if first_entry["warmup_time"] > 0:
            for t in range(warmup_start, warmup_end, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "WARM UP",
                    "program": program,
                    "conflict": False
                })

        # Add equipment blocks sequentially from warmup end, one per
        # apparatus slot, using each slot's preferred equipment option
        for entry in entries:
            equip = entry["options"][0][1]
            start = cursor
            end = cursor + entry["block_time"]

            # Check if this equipment is already used at this time
            conflict = False
            for (existing_start, existing_end, existing_program, existing_col) in equipment_time_usage[equip]:
                if start < existing_end and existing_start < end:
                    conflict = True
                    break

            equipment_time_usage[equip].append(
                (start, end, program, print_col)
            )

            for t in range(start, end, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": equip,
                    "program": program,
                    "conflict": conflict
                })
            cursor = end

        # Add cooldown
        if first_entry["cooldown_time"] > 0:
            cooldown_end = cursor + first_entry["cooldown_time"]
            for t in range(cursor, cooldown_end, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "COOL DOWN",
                    "program": program,
                    "conflict": False
                })

    # Collect conflict descriptions
    conflicts = []
    for equip, usages in equipment_time_usage.items():
        for i in range(len(usages)):
            for j in range(i + 1, len(usages)):
                a_start, a_end, a_prog, a_col = usages[i]
                b_start, b_end, b_prog, b_col = usages[j]
                if a_start < b_end and b_start < a_end:
                    conflicts.append(
                        f"{equip}: {a_prog} (col {a_col}) and "
                        f"{b_prog} (col {b_col}) overlap"
                    )

    return {"coaches": list(coaches.values()), "conflicts": conflicts}

def solve_model(model, equip_intervals, class_usage_list=None):

    class_usage_list = class_usage_list or {}
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 30.0
    status = solver.Solve(model)
    logger.debug("Solver status: %s", solver.StatusName(status))

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        logger.warning("Cannot be solved: %s", solver.StatusName(status))
        # build unresolved schedule from raw requested times
        unresolved = build_unresolved_schedule(equip_intervals)
        return {
            "status": "infeasible",
            "coaches": unresolved["coaches"],
            "conflicts": unresolved["conflicts"]
        }

    # Group equip_intervals by (print_col, requested_time) — one group per class
   
    class_groups = defaultdict(list)
    for entry in equip_intervals:
        class_key = (entry["print_col"], entry["requested_time"])
        class_groups[class_key].append(entry)

    logger.debug("CLASS GROUPS IN SOLVE MODEL: %s", list(class_groups.keys()))
    # Sort classes within each coach by actual solved start time
    # Then sort all classes across coaches by print_col then start time
    sorted_classes = sorted(
        class_groups.items(),
        key=lambda x: (x[0][0], solver.Value(x[1][0]["start"]))
    )

    coaches = {}

    for (print_col, requested_time), entries in sorted_classes:
        if print_col not in coaches:
            coaches[print_col] = {
                "print_col": print_col,
                "blocks": []
            }

        # Sort apparatus-slot entries within this class by solved start time
        entries_sorted = sorted(entries, key=lambda e: solver.Value(e["start"]))
        first_entry = entries_sorted[0]
        last_entry = entries_sorted[-1]

        # 1. Add warmup blocks for this class
        if first_entry["warmup_time"] > 0:
            warmup_start = first_entry["start_minutes"]
            warmup_end = warmup_start + first_entry["warmup_time"]
            for t in range(warmup_start, warmup_end, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "WARM UP",
                    "program": first_entry["program"]
                })

        # 2. Add equipment blocks for this class in solved order, resolving
        # which equipment option the solver actually picked for each slot
        for entry in entries_sorted:
            start_min = solver.Value(entry["start"])
            end_min = solver.Value(entry["end"])
            chosen_equip = next(
                equip for presence, equip in entry["options"]
                if solver.Value(presence) == 1
            )
            logger.debug(
                "%s | col %s | %s | %s --> %s",
                entry["program"], print_col, chosen_equip,
                to_time_str(start_min), to_time_str(end_min)
            )
            for t in range(start_min, end_min, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": chosen_equip,
                    "program": entry["program"]
                })

        # 2b. Add break block if competitive class
        class_key = (entries_sorted[0]["print_col"], entries_sorted[0]["requested_time"])
        #retrieve break from class_usage_list if present
        usage_key = (
            entries_sorted[0]["program"],
            entries_sorted[0]["print_col"],
            entries_sorted[0]["requested_time"]
        )

        logger.debug("looking up break | usage_key=%s | keys in class_usage_list=%s",
                     usage_key, list(class_usage_list.keys()))

        break_data = class_usage_list.get(usage_key, {}).get("break")

        logger.debug("break_data found: %s", break_data is not None)
        logger.debug("BREAK CHECK | usage_key=%s | break_data=%s",
                     usage_key, break_data is not None)

        if break_data:
            try:
                b_start = solver.Value(break_data["start"])
                b_end = solver.Value(break_data["end"])
                logger.debug("BREAK OUTPUT | %s --> %s",
                            to_time_str(b_start), to_time_str(b_end))
                for t in range(b_start, b_end, 5):
                    coaches[print_col]["blocks"].append({
                        "time": to_time_str(t),
                        "label": "BREAK",
                        "program": entries_sorted[0]["program"]
                    })
            except Exception as e:
                logger.error("BREAK VALUE ERROR | %s", str(e))

        # 2c. Add conditioning block if present
        cond_data = class_usage_list.get(usage_key, {}).get("conditioning")
        if cond_data:
            try:
                c_start = solver.Value(cond_data["start"])
                c_end = solver.Value(cond_data["end"])
                logger.debug("CONDITIONING OUTPUT | %s --> %s",
                             to_time_str(c_start), to_time_str(c_end))
                for t in range(c_start, c_end, 5):
                    coaches[print_col]["blocks"].append({
                        "time": to_time_str(t),
                        "label": "CONDITIONING",
                        "program": entries_sorted[0]["program"]
                    })
            except Exception as e:
                logger.error("CONDITIONING VALUE ERROR | %s", str(e))

        # 3. Add cooldown blocks for this class
        if last_entry["cooldown_time"] > 0:
            candidates = [solver.Value(last_entry["end"])]
            if break_data:
                candidates.append(solver.Value(break_data["end"]))
            if cond_data:
                candidates.append(solver.Value(cond_data["end"]))
            cooldown_start = max(candidates)
            cooldown_end = cooldown_start + last_entry["cooldown_time"]
            for t in range(cooldown_start, cooldown_end, 5):
                coaches[print_col]["blocks"].append({
                    "time": to_time_str(t),
                    "label": "COOL DOWN",
                    "program": last_entry["program"]
                })

    for print_col, coach_data in coaches.items():
        coach_data["blocks"].sort(key=lambda b: b["time"])

    return {"status": "ok", "coaches": list(coaches.values())}




if __name__ == "__main__":
   
    #local test - mirrors what apps script would send

    test_classes = [
        {
            "print_col": "D",
            "program": "KINDER",
            "requested_time": "4:15",
            "start_minutes": 255,
            "warmup_time": 10,
            "block_time": 10,
            "cooldown_time": 5
        },
        {
            "print_col": "E",
            "program": "TOTS",
            "requested_time": "4:15",
            "start_minutes": 255,
            "warmup_time": 10,
            "block_time": 10,
            "cooldown_time": 5
        }
    ]
    test_event_map = [
        # Legacy flat-list format — still fully supported, no substitution.
        {"program": "KINDER", "events": ["FLOOR", "MINI BEAM", "MINI BAR"]},
        # New apparatus-keyed format — solver can substitute equipment,
        # preferring the first-listed (mini) option when available.
        {"program": "TOTS", "events": {
            "bars": ["MINI BARS", "BARS"],
            "floor": ["MINI FLOOR", "BIG FLOOR", "FR FLOOR"],
        }},
    ]

    result = run_scheduler("TUESDAY", test_classes, test_event_map)
    for coach in result["coaches"]:
        for block in coach["blocks"]:
            print(block["time"], block["label"])