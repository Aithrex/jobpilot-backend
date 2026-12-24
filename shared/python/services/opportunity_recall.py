"""Secondary occupations supported by the job duties and ONE applied resume.

These tags expand discovery only. Never use them to add points to a fit score.
"""
import re

SOFTWARE = "software_engineering"
ML = "data_science"
OPS = "devops"
DATA = "data_engineering"
BI = "data_analysis"
FAMILIES = {SOFTWARE, ML, OPS, DATA, BI, "security"}
# Prioritize ambiguous titles for scheduled re-reading. Retrieval does not depend on this list.
PRIORITY = (r"\b(?:product engineer|engineer,? product|data scientist|security specialist|"
            r"aiml resident|graduate program(?:me)?|lead assistant manager|perception engineer|database engineer|"
            r"technical staff|analytics engineer|inference engineer|applied ai|machine learning)\b")
WEB = {"rest api", "microservices", "fastapi", "django", "flask", "spring boot",
       "express.js", "node.js", "graphql", "grpc"}
UI = {"react", "angular", "vue", "next.js", "typescript", "javascript"}
MODELS = {"pytorch", "tensorflow", "deep learning", "scikit-learn", "machine learning",
          "computer vision", "nlp", "hugging face", "llm", "langchain", "ai agents"}
CLOUD = {"aws", "azure", "gcp", "terraform", "iam", "ci/cd", "kubernetes", "docker", "linux"}
SPECIAL = {"cuda", "lidar", "radar", "ros", "fpga", "verilog", "sap", "salesforce",
           "snowflake", "databricks", "servicenow", "kotlin", "swift", "rust"}
CHECKS = SPECIAL | {"doctorate", "clearance", "enrollment"}
TRACKS = {"product", "automation", "builder", "models", "developer_tools", "agents",
          "residency", "sensor", "perception", "infrastructure", "analytics", "pipelines",
          "training", "database", "specialist", "leadership"}


def checks(text):
    found = set()
    for line in re.split(r"[\n;•]|(?<!ph)\.\s+", text):
        if re.search(r"\b(?:preferred|nice to have|a plus|optional|not required|equivalent|"
                     r"or similar|or related|not necessary|desirable)\b", line):
            continue
        must = re.search(r"\b(?:must|required|minimum|need to|at least)\b|\d+\+? years? of", line)
        if re.search(r"\b(?:ph\.?d|doctorate|doctoral degree)\b", line) and must and not re.search(
                r"\b(?:master|bachelor|ms|m\.s|bs|b\.s|pursuing|enrolled|student|candidate|or)\b", line):
            found.add("doctorate")
        if must and re.search(r"\b(?:active|current) (?:\w+ ){0,3}clearance\b", line) and "obtain" not in line:
            found.add("clearance")
        if re.search(r"\bmust (?:be |remain )?(?:currently )?enrolled\b", line):
            found.add("enrollment")
        if must and " or " not in line and re.search(
                r"\b(?:experience (?:in|with)|proficiency in|expertise in|years? of|must know)\b", line):
            for tool in re.findall(r"\b(?:experience (?:in|with)|proficiency in|expertise in|must know)"
                                   r" (?:using )?([a-z]+)\b", line):
                if tool in SPECIAL:
                    found.add(tool)
    return sorted(found)


def extract(title, body):
    title = (title or "").lower()
    raw = (body or "").lower()[:40000]
    text = " ".join(raw.split())
    families, tracks = set(), set()

    def add(track, *roles):
        tracks.add(track)
        families.update(roles)

    if re.search(r"\b(?:product manager|director|sourcer|pre-sales|phd|research intern|trader|"
                 r"marketing|vice president|consultant|commercial|intern(?:ship)?|offensive|"
                 r"bioinformatician|legal|scientist.{0,12}drug|tissue|billing|accounting)\b", title):
        return dict(duty_families=[], duty_tracks=[], mandatory_checks=checks(raw))
    if re.search(r"\b(?:staff|principal|lead|manager)\b", title) and not re.search(
            r"technical staff|(?:build|deploy)ing machine learning models", text + " " + title):
        add("leadership")
    if re.search(r"\b(?:database engineer|database developer)\b", title) and "java" in text:
        add("database", SOFTWARE, DATA)
    if re.search(r"\b(?:software engineers? (?:at|with|who)|(?:build|building|ship|develop) "
                 r"(?:(?:product-driven|production|scalable|backend|web) ){0,2}software\b|"
                 r"as a (?:junior |senior )?developer\b|(?:build|develop|design) (?:\w+ ){0,3}apis?\b)", text):
        add("product", SOFTWARE)
        if re.search(r"\b(?:onboarding automation|erp integrations?)\b", title + " " + text):
            add("automation", SOFTWARE)
    if re.search(r"\b(?:machine learning|ai/ml|llms?|deep learning|computer vision|ai agents)\b", text):
        if re.search(r"\b(?:data scien\w+|ai|aiml|ml|machine learning|inference|perception|"
                     r"technical staff|quantitative|genai)\b", title) or re.search(
                r"\b(?:build|develop|train|deploy|deploying|fine-tun\w+) (?:\S+ ){0,4}"
                r"(?:machine learning|ai agents|llms?|deep learning)\b", text):
            add("models", ML)
        if re.search(r"\b(?:junior developer|software engineering|mlops|production software|"
                     r"deploying machine learning|deploy ai|developer-facing|ai/ml experience)\b", text):
            add("builder", SOFTWARE, ML)
        if "python" in text and re.search(r"tensorflow|scikit.learn|pytorch", text) and "models" in tracks:
            add("models", SOFTWARE)
        if "developer-facing" in text:
            add("developer_tools", SOFTWARE, ML)
        if "agents" in text and re.search(r"llm|agentic", text):
            add("agents", ML)
        if re.search(r"\b(?:resident|graduate program(?:me)?)\b", title):
            add("residency", ML)
            if re.search(r"sensing|cellular|audio|chip|hardware", title):
                add("sensor", ML)
        if "fine-tun" in text and "pytorch" in text:
            add("training", ML)
        if "perception" in title:
            add("perception", ML)
    if "security" in title and "infrastructure" in title and re.search(
            r"infrastructure[ -]as[ -]code|policy[ -]as[ -]code", text) and re.search(
            r"security tooling|security automation|security controls|security baselines", text):
        add("infrastructure", OPS, "security")
    if re.search(r"\b(?:build|design|develop|maintain|manage)(?:ing)? (?:\S+ ){0,5}"
                 r"(?:etl|data pipelines|data warehouses|data platforms)\b", text):
        add("pipelines", DATA)
    if re.search(r"\b(?:build|design|develop|maintain|create)(?:ing)? (?:\S+ ){0,4}"
                 r"(?:dashboards|bi reports|analytical models)\b", text):
        add("analytics", BI)
    if re.search(r"\b(?:application security|security research|biosignal|quantitative|"
                 r"graphics|process intelligence|fraud analytics|scientific literature|"
                 r"development manager|group manager|manual tester|power generation|research analyst|"
                 r"cyber defense|property|revenue|quant analytics|biometrics|strategist|"
                 r"cybersecurity|drug discovery|signal processing|robotics)\b", title) or re.search(
            r"\b(?:years? of experience developing perception systems|experience with c/c\+\+, swift|"
            r"databricks.{0,60}lakehouse)\b", text):
        add("specialist")
    return dict(duty_families=sorted(families), duty_tracks=sorted(tracks), mandatory_checks=checks(raw))


def verification(req, prof):
    missing = set(req.get("mandatory_checks") or ())
    if (prof.get("degree_level") or 0) >= 4:
        missing.discard("doctorate")
    if missing.intersection(SPECIAL):
        missing -= set(prof.get("experience_skills") or ())
    if "clearance" in missing and re.search(r"\bactive (?:\w+ ){0,3}clearance\b", prof.get("all_text") or ""):
        missing.discard("clearance")
    return missing


def match(req, prof):
    from services import fit_score
    roles = set(prof.get("families") or ())
    roles.update(fit_score.classify_role(t) for t in prof.get("declared_target_roles") or ())
    aligned = roles.intersection(req.get("duty_families") or ())
    if not aligned:
        return None
    skills = set(prof.get("experience_skills") or ())
    tracks = set(req.get("duty_tracks") or ())
    years = prof.get("years")
    minimum = ((req.get("jd") or {}).get("experience") or {}).get("min_years")
    if isinstance(minimum, (float, int)) and years is not None and minimum > years:
        return None
    overlap = skills.intersection(fit_score._hard_skills(req.get("required_skills") or ()))
    models = skills & MODELS
    direct = related = False
    required = set(req.get("required_skills") or ())
    if "specialist" in tracks or "patient care" in required:
        return None
    if "leadership" in tracks and not ({"databricks", "spark"} <= overlap or
                                        {"ai agents", "distributed systems"} <= overlap):
        return None
    if "cuda" in required and not skills.intersection({"cuda", "c++"}):
        return None
    if "database" in tracks:
        related = "java" in overlap and bool(skills & {"sql", "mysql", "postgresql", "redis"})
    elif "infrastructure" in tracks and aligned.intersection({OPS, "security"}):
        direct = len(skills & CLOUD) >= 3 and bool(skills & {"terraform", "iam"}) and bool(overlap)
        related = len(skills & CLOUD) >= 3 and len(overlap) >= 2
    elif "residency" in tracks:
        if years is not None and years > 2:
            return None
        related = ML in aligned and "python" in skills and len(models) >= 2
        direct = related and "sensor" not in tracks and (prof.get("degree_level") or 0) >= 3
    elif "developer_tools" in tracks:
        direct = "pytorch" in models and "python" in skills and bool(skills & UI)
        related = (years is None or years >= 1) and len(overlap) >= 2 and bool(models or skills & UI)
    elif "product" in tracks and SOFTWARE in aligned and ("models" not in tracks or "automation" in tracks):
        related = bool(skills & WEB) and bool(skills & UI or len(skills & WEB) >= 2)
        direct = related and bool(skills & UI) and (years or 0) >= (minimum or 1)
        if "automation" in tracks:
            direct = direct and bool({"ai agents", "etl"} <= skills)
            related = related and bool(skills & {"ai agents", "etl", "llm"})
    elif tracks.intersection({"builder", "models"}) and aligned.intersection({ML, SOFTWARE}):
        related = (len(overlap) >= 3 and len(models & overlap) >= 2 and "python" in overlap) or (
            {"python", "pandas"} <= skills and "builder" in tracks and "product" in tracks)
        if "training" in tracks and years == 0 and "pytorch" not in overlap:
            return None
        if "perception" in tracks:
            related = related and "computer vision" in models
            direct = related and {"lidar", "deep learning", "python"} <= overlap
        elif "agents" in tracks:
            related = related and "llm" in overlap
            direct = ML in aligned and {"langchain", "llm"} <= overlap and len(models & overlap) >= 3
            if "training" in tracks:
                direct = direct and "pytorch" in models
        elif "builder" in tracks and "product" in tracks:
            direct = {"python", "pandas", "scikit-learn"} <= skills and {"python", "pandas"} <= required
    if tracks.intersection({"analytics", "pipelines"}) and aligned.intersection({BI, DATA}):
        related |= len(overlap) >= 4 and len(overlap & {
            "sql", "tableau", "power bi", "dbt", "airflow", "spark", "etl", "data visualization"}) >= 2
    if not (direct or related):
        return None
    if verification(req, prof) or req.get("enrollment_required") or "leadership" in tracks:
        return "related"
    return "direct" if direct else "related"


def audit(email, source, rows):
    """Independent newest and rotating historical samples, after byte trimming.

    A flag calls for investigation, not an assertion the user must see it.
    Policy, geography and explicit selections can still explain an absence.
    """
    import logging
    import time
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    from services import fit_score, inventory_feed as feed, job_inventory_service as inv

    profiles = fit_score.load_profiles_for_user(email)
    if not profiles:
        return {}
    retained = {r.get("job_id") for r in rows}
    retained.update(v.get("job_id") for r in rows for v in r.get("source_variants") or [])
    sources = ["workday"] if source == "workday" else list(feed.CAREER_FEED_SOURCES)
    now = datetime.now(timezone.utc)
    counts = Counter(scanned=0, direct_absent=0, related_absent=0, untagged_overlap=0)
    deadline = time.monotonic() + 2
    applied = [set(fit_score._hard_skills(p["profile"].get("experience_skills") or ())) for p in profiles]
    for offset in (0, 1 + int(now.timestamp() // 1800) % 29):
        end = now - timedelta(days=offset)
        query = {"status": inv.STATUS_ACTIVE, "source": {"$in": sources},
                 "posted_at": {"$gt": end - timedelta(days=1), "$lte": end}}
        sample = inv._postings().find(query, {"job_id": 1, "requirements": 1}, max_time_ms=900)
        for doc in sample.sort("posted_at", -1).limit(100):
            if time.monotonic() >= deadline:
                counts["truncated"] += 1
                break
            counts["scanned"] += 1
            if doc.get("job_id") in retained:
                continue
            req = doc.get("requirements") or {}
            skills = set(req.get("required_skills") or ())
            tiers = {match(req, p["profile"]) for p in profiles}
            if "direct" in tiers:
                counts["direct_absent"] += 1
            elif "related" in tiers:
                counts["related_absent"] += 1
            elif any(len(s & skills) >= 5 for s in applied):
                counts["untagged_overlap"] += 1
    logging.getLogger(__name__).info("board recall audit source=%s counts=%s", source, dict(counts))
    return dict(counts)
