"""Generate read-only state predicates. Interpret only direct evidence from TLC."""

import re


def wrapper(module, name, watches):
    if not module.isidentifier() or not watches:
        raise ValueError("Expected a module name and one or more watches")
    expressions = []
    for row in watches.values():
        predicate = row["predicate"]
        if re.search(r"\b(?:Print|PrintT|RandomElement|TLCSet|TLCGet)\b|'", predicate):
            raise ValueError("Watches require pure, unprimed state predicates")
        if "WatchEnter" in row["properties"]:
            raise ValueError("WatchEnter is reserved")
        expressions.append(f"({predicate})")
    return (
        f"---- MODULE {name} ----\nEXTENDS {module}, TLC\n"
        + "WatchPredicates == <<\n    "
        + ",\n    ".join(expressions)
        + "\n>>\n"
        + "WatchEnter == IF FALSE THEN WatchPredicates[1] ELSE TRUE\n====\n"
    )


def vmflags(tools, path, rows):
    # Only the JDK 21–23 observer needs access to the JDK's internal ASM classes.
    exports = []
    if (tools / "classes/CheckObserver.class").is_file():
        exports.append("--add-exports=java.base/jdk.internal.org.objectweb.asm=ALL-UNNAMED")
    return [
        *exports,
        "-javaagent:" + str(tools / "check-observer.jar"),
        "-Dwatch.log=" + str(path / "events.tsv"),
        "-Dwatch.associations=" + ";".join(",".join(r["properties"]) for r in rows.values()),
    ]


def config(text):
    return "INVARIANT WatchEnter\n" + text


def analyze(directory, watches, rc, timed):
    p = directory / "events.tsv"
    names = []
    configured = []
    temporal = []
    invalid = None
    observed = {k: dict(first=None, joint=None, checks={n: {} for n in r["properties"]}) for k, r in watches.items()}
    keys = list(watches)
    allprops = {}

    def point(v, z):
        return [int(v), int(z)]

    for line in p.read_text(errors="replace").splitlines() if p.exists() else []:
        f = line.split("\t")
        typ = f[0]
        if typ == "INVALID":
            invalid = " ".join(f[1:])
            break
        if typ == "DECLARED":
            if not keys or f[1] != "WatchEnter":
                configured.append(f[1])
        elif typ == "TEMPORAL":
            temporal.append(f[1])
        elif typ == "ORDER":
            names = f[1:]
            allprops = {n: {} for n in (names[1:] if keys else names)}
        elif typ == "RESULT":
            _, i, t, v, z = f
            allprops[names[int(i)]][t] = point(v, z)
        elif typ in ("SEEN", "JOINT"):
            _, j, v, z, *extra = f
            obs = observed[keys[int(j)]]
            if typ == "JOINT" and extra:
                obs["joint_false"] = list(filter(None, extra[0].split(",")))
            obs["first" if typ == "SEEN" else "joint"] = point(v, z)
        elif typ == "CHECK":
            _, j, i, t, v, z = f
            observed[keys[int(j)]]["checks"][names[int(i)]][t] = point(v, z)
        else:
            invalid = "Unknown observer record"
            break
    if not names or (keys and names[0] != "WatchEnter"):
        invalid = invalid or "No validated TLC callback"
    if not timed and rc not in (0, 12, 13):
        invalid = invalid or f"TLC exited with {rc}"
    for row in observed.values():
        if row["joint"] and (
            not row["first"]
            or not all(row["checks"].values())
            or not set(row.get("joint_false", [])) <= set(row["checks"])
        ):
            invalid = "Inconsistent joint evidence"
    for row in observed.values():
        row["missing"] = [n for n in row["checks"] if n not in allprops]
        row["unreturned"] = [n for n, x in row["checks"].items() if n in allprops and not x]
        row["failed"] = [n for n, x in row["checks"].items() if "false" in x]
        row["status"] = (
            "UNVERIFIED"
            if invalid
            else "NOT_OBSERVED"
            if not row["first"]
            else "NOT_ACTIVE"
            if row["missing"]
            else "NO_JOINT_RESULT"
            if not row["joint"]
            else "EVALUATED"
        )
    return dict(
        rc=rc,
        timed_out=timed,
        invalid=invalid,
        invariants=configured,
        other_properties=temporal,
        results=allprops,
        scenarios=observed,
    )
