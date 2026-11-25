from datetime import date, timedelta
from hashlib import sha256
from itertools import count
import math
import re


SPORT = {"sportTypeId": 1, "sportTypeKey": "running"}
STEP_IDS = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4, "rest": 5}
CONDITIONS = {"lap.button": 1, "time": 2, "distance": 3, "iterations": 7}
TARGET_IDS = {"no.target": 1, "heart.rate.zone": 4, "pace.zone": 6}
COROS_STEPS = {1: "warmup", 2: "interval", 3: "recovery", 4: "cooldown"}
COROS_ENDINGS = {1: "meters", 2: "seconds", 4: "lap"}
COROS_UNITS = {1: "bpm", 2: "sec/km"}


def keys(obj, required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= obj.keys() <= set(required) | set(optional):
        raise ValueError("unexpected or missing JSON fields")


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected integer in range {low}–{high}")
    return value


def descriptor(prefix, name, ids):
    return {f"{prefix}Id": ids[name], f"{prefix}Key": name}


def target_fields(target):
    if target is None:
        return {"targetType": descriptor("workoutTargetType", "no.target", TARGET_IDS)}
    keys(target, ("unit", "min", "max"))
    unit = target["unit"]
    if unit == "sec/km":
        bounds = (120, 1499)
        target_key = "pace.zone"
    elif unit == "bpm":
        bounds = (30, 240)
        target_key = "heart.rate.zone"
    else:
        raise ValueError("target unit must be sec/km or bpm")
    low = integer(target["min"], *bounds)
    high = integer(target["max"], low, bounds[1])
    low, high = (1000 / low, 1000 / high) if unit == "sec/km" else (low, high)
    return {
        "targetType": descriptor("workoutTargetType", target_key, TARGET_IDS),
        "targetValueOne": low,
        "targetValueTwo": high,
    }


def build_steps(steps, order, allow_repeat=True):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 50:
        raise ValueError("expected 1–50 workout steps")
    result = []
    for step in steps:
        if isinstance(step, dict) and "repeat" in step:
            if not allow_repeat:
                raise ValueError("repeat groups may not be nested")
            keys(step, ("repeat", "steps"))
            repeats = integer(step["repeat"], 1, 20)
            if repeats == 1:
                result.extend(build_steps(step["steps"], order, False))
                continue
            group_order = next(order)
            result.append({
                "type": "RepeatGroupDTO",
                "stepOrder": group_order,
                "stepType": descriptor("stepType", "repeat", {"repeat": 6}),
                "endCondition": descriptor("conditionType", "iterations", CONDITIONS),
                "endConditionValue": repeats,
                "numberOfIterations": repeats,
                "workoutSteps": build_steps(step["steps"], order, False),
            })
            continue
        keys(step, ("type", "target"), ("seconds", "meters", "lap"))
        step_type = step["type"]
        if step_type not in STEP_IDS:
            raise ValueError("unexpected workout step type")
        endings = step.keys() & {"seconds", "meters", "lap"}
        if len(endings) != 1:
            raise ValueError("each step needs exactly one ending: seconds, meters, or lap")
        ending = endings.pop()
        if ending == "lap" and step["lap"] is not True:
            raise ValueError("lap must be true")
        limits = {"seconds": ("time", 21600), "meters": ("distance", 100000), "lap": ("lap.button", 0)}
        condition, limit = limits[ending]
        result.append({
            "type": "ExecutableStepDTO",
            "stepOrder": next(order),
            "stepType": descriptor("stepType", step_type, STEP_IDS),
            "endCondition": descriptor("conditionType", condition, CONDITIONS),
            **({"endConditionValue": integer(step[ending], 1, limit)} if limit else {}),
            **target_fields(step["target"]),
        })
    return result


def coros_target(section, zones):
    fields = section.keys() & {"sectionIntensity", "intensityValueStart", "intensityValueEnd",
                               "intensityPercentStart", "intensityPercentEnd"}
    if not fields and "intensityType" not in section:
        return None
    unit = COROS_UNITS.get(section.get("intensityType"))
    if unit is None:
        raise ValueError("COROS intensity is unsupported; confirm the actual pace or heart-rate target")
    if fields == {"intensityValueStart", "intensityValueEnd"}:
        bounds = sorted((section["intensityValueStart"], section["intensityValueEnd"]))
    elif fields == {"sectionIntensity"}:
        zone = integer(section["sectionIntensity"], 1, 6)
        bounds = zones.get(unit, {}).get(str(zone))
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise ValueError(f"COROS zone {zone} ({unit}) needs the two bounds shown in COROS")
    else:
        raise ValueError("COROS intensity needs one complete absolute range or a verified zone range")
    return {"unit": unit, "min": bounds[0], "max": bounds[1]}


def coros_steps(sections, zones, allow_repeat=True):
    if not isinstance(sections, list) or not 1 <= len(sections) <= 50:
        raise ValueError("COROS workout must have 1–50 sections")
    steps = []
    for section in sections:
        if isinstance(section, dict) and section.get("intervalGroup") is True:
            if not allow_repeat:
                raise ValueError("COROS repeat groups may not be nested")
            keys(section, ("intervalGroup", "repeats", "sets"))
            steps.append({"repeat": section["repeats"], "steps": coros_steps(section["sets"], zones, False)})
            continue
        keys(section, ("sectionType", "targetType"), ("intervalGroup", "targetValue", "intensityType",
             "sectionIntensity", "intensityValueStart", "intensityValueEnd", "intensityPercentStart",
             "intensityPercentEnd"))
        step_type = COROS_STEPS.get(section["sectionType"])
        ending = COROS_ENDINGS.get(section["targetType"])
        if not step_type or not ending or section.get("intervalGroup", False) is not False:
            raise ValueError("COROS section type or ending is unsupported")
        if ending == "lap" and "targetValue" in section:
            raise ValueError("COROS lap-ended section cannot have a preset value")
        steps.append({"type": step_type, ending: True if ending == "lap" else section.get("targetValue"),
                      "target": coros_target(section, zones)})
    return steps


def from_coros(document):
    keys(document, ("coros_workouts",), ("coros_zones",))
    zones = document.get("coros_zones", {})
    keys(zones, (), ("sec/km", "bpm"))
    for group in zones.values():
        keys(group, (), tuple(str(zone) for zone in range(1, 7)))
    workouts = document["coros_workouts"]
    if not isinstance(workouts, list) or not 1 <= len(workouts) <= 14:
        raise ValueError("COROS request must contain 1–14 running workouts")
    entries = []
    for workout in workouts:
        keys(workout, ("key", "date", "name", "complete", "course"))
        if workout["complete"] is not True:
            raise ValueError("COROS returned a partial workout; confirm the missing sections before sending")
        course = workout["course"]
        keys(course, ("sportType", "sections"))
        if course["sportType"] != 1:
            raise ValueError("COROS course must be a running workout for this workflow")
        entries.append({"key": workout["key"], "date": workout["date"], "name": workout["name"],
                        "steps": coros_steps(course["sections"], zones)})
    return {"workouts": entries}


def prepare(document, today):
    if isinstance(document, dict) and "coros_workouts" in document:
        document = from_coros(document)
    keys(document, ("workouts",))
    entries = document["workouts"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 14:
        raise ValueError("expected 1–14 running workouts")
    jobs = []
    seen = set()
    for entry in entries:
        keys(entry, ("key", "date", "name", "steps"))
        day = date.fromisoformat(entry["date"])
        if day.isoformat() != entry["date"] or not today <= day <= today + timedelta(days=90):
            raise ValueError("workout date must be between today and 90 days ahead, Taiwan time")
        key, name = entry["key"], entry["name"].strip()
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", key) or not name or not name.isprintable():
            raise ValueError("invalid workout key or name")
        marker = f" [GW-{sha256(f'{day}:{key}'.encode()).hexdigest()[:12]}]"
        if marker in seen:
            raise ValueError("duplicate workout key and date in request")
        seen.add(marker)
        order = count(1)
        steps = build_steps(entry["steps"], order)
        if next(order) > 51:
            raise ValueError("Garmin supports up to 50 workout steps including group headers")
        payload = {
            "workoutName": name[:46] + marker,
            "sportType": SPORT,
            "workoutSegments": [{"segmentOrder": 1, "sportType": SPORT, "workoutSteps": steps}],
        }
        jobs.append((day, marker, payload))
    return jobs


def same_steps(expected, actual):
    if not isinstance(actual, list) or len(expected) != len(actual):
        return False
    for wanted, got in zip(expected, actual):
        for field, identifier in (("stepType", "stepTypeId"), ("endCondition", "conditionTypeId"),
                                  ("targetType", "workoutTargetTypeId")):
            if (wanted.get(field) or {}).get(identifier) != (got.get(field) or {}).get(identifier):
                return False
        for field in ("endConditionValue", "numberOfIterations", "targetValueOne", "targetValueTwo"):
            if field in wanted and (
                not isinstance(got.get(field), (int, float))
                or not math.isclose(wanted[field], got[field], abs_tol=0.001)
            ):
                return False
        if "workoutSteps" in wanted and not same_steps(wanted["workoutSteps"], got.get("workoutSteps")):
            return False
    return True


def workout_matches(expected, actual):
    segments = actual.get("workoutSegments")
    return (actual.get("workoutName") == expected["workoutName"] and isinstance(segments, list)
            and len(segments) == 1 and same_steps(expected["workoutSegments"][0]["workoutSteps"],
                                                  segments[0].get("workoutSteps")))


def workout_library(garmin):
    for offset in range(0, 10000, 50):
        page = garmin.get_workouts(start=offset, limit=50)
        if not isinstance(page, list):
            raise RuntimeError("unexpected Garmin workout library response")
        yield from page
        if len(page) < 50:
            return
    raise RuntimeError("Garmin workout library pagination limit reached")


def on_calendar(garmin, day, workout_id, name):
    items = garmin.get_scheduled_workouts(day.year, day.month).get("calendarItems")
    if not isinstance(items, list):
        raise RuntimeError("unexpected Garmin calendar response")
    return any(
        item.get("date") == day.isoformat()
        and str(item.get("itemType", "")).lower() == "workout"
        and (str(item.get("workoutId")) == str(workout_id) or item.get("title") == name)
        for item in items
    )


def send(garmin, jobs):
    templates = list(workout_library(garmin))
    for day, marker, payload in jobs:
        matches = [row for row in templates if str(row.get("workoutName", "")).endswith(marker)]
        if len(matches) > 1:
            raise RuntimeError("more than one Garmin workout matches this request key")
        if matches:
            workout_id = matches[0]["workoutId"]
            if not workout_matches(payload, garmin.get_workout_by_id(workout_id)):
                garmin.update_workout(workout_id, payload)
        else:
            workout_id = garmin.upload_workout(payload)["workoutId"]
        if not workout_matches(payload, garmin.get_workout_by_id(workout_id)):
            raise RuntimeError("Garmin changed the workout steps or targets; calendar write stopped")
        name = payload["workoutName"]
        if not on_calendar(garmin, day, workout_id, name):
            garmin.schedule_workout(workout_id, day.isoformat())
        if not on_calendar(garmin, day, workout_id, name):
            raise RuntimeError("Garmin calendar read-back could not confirm the scheduled workout")
