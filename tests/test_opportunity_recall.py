from services import fit_score, opportunity_recall as recall, resume_service


def profile(*skills, years=4, family="software_engineering"):
    return {"profile": {"experience_skills": set(skills), "families": {family},
                        "years": years, "degree_level": 2, "tech": {"role_specialties": ["backend"]}}}


def test_product_duties_require_one_applied_resume():
    req = fit_score.extract_requirements(
        "Software engineers design and build production software and APIs. "
        "3 years of experience building production software. React, Python and SQL.", "Product Engineer")
    assert "software_engineering" in req["duty_families"]
    assert recall.match(req, profile("react", "rest api", "sql")["profile"]) == "direct"
    assert not recall.match(req, profile("react")["profile"])
    assert not recall.match(req, profile("react", "rest api", "sql", years=2)["profile"])
    assert not recall.match(req, dict(profile("sql")["profile"], listed_skills={"react", "python"}))
    assert not recall.match(req, profile("python", "react", "sql", family="nursing")["profile"])


def test_multi_family_and_related():
    req = fit_score.extract_requirements("As a junior developer you will develop machine learning models "
                                         "and production software with Python, pandas and scikit-learn.",
                                         "Data Scientist")
    assert set(req["duty_families"]) >= {"software_engineering", "data_science"}
    assert recall.match(req, profile("python", "pandas", "scikit-learn")["profile"]) == "direct"
    assert recall.match(req, profile("python", "pandas", "aws")["profile"]) == "related"
    assert not recall.extract("Wafer Yield Engineer", "Report defects using Python and work with software engineers.")["duty_families"]


def test_qualification_scope():
    for text in ("PhD preferred.", "MS or PhD required.", "Ability to obtain clearance.",
                 "PhD or equivalent experience required.", "Active clearance not required."):
        assert not recall.extract("Engineer", text)["mandatory_checks"]
    for text in ("PhD required.", "Must hold an active security clearance.", "Must be currently enrolled in college.",
                 "Required experience with CUDA."):
        assert recall.extract("Engineer", text)["mandatory_checks"], text


def test_review_is_trimmed_first():
    data = {"jobs": [{"related_opportunity": True, "match_score": 95, "days_ago": 0, "pad": "x"*500},
                     {"match_score": 52, "days_ago": 15, "pad": "x"*500}]}
    assert resume_service.fit_feed_result(data, 1050, personalized=True)["jobs"] == data["jobs"][1:]


def test_conditional_graduation_and_tools_are_not_requirements():
    req = fit_score.extract_requirements(
        "Applicants who are currently enrolled in a degree program must graduate before this program. "
        "Proficiency in one of Python, C++, Swift, and/or R. Our stack includes Kotlin.", "AI Resident")
    assert not req["enrollment_required"]
    assert not req["mandatory_checks"]


def test_cross_family_retrieval_and_independent_audit(monkeypatch):
    from datetime import datetime, timezone
    from services import experience_view, inventory_feed as feed, job_inventory_service as inv
    now = datetime.now(timezone.utc)
    email = "duties@example.test"
    cv = profile("react", "rest api", "python", "sql")
    req = fit_score.extract_requirements(
        "Software engineers design and build production software and APIs with React, Python, SQL.",
        "Product Engineer")
    assert inv._secondary_fields(req)["duty_tracks"] == ["product"]
    posts = inv._postings()
    for source in ("workday", "career-pages"):
        posts.insert_one(dict(job_id="supplement-" + source, source=source, source_job_id="duties",
                              title_raw="Product Engineer", role_family="hardware_engineering",
                              status="active", cost_class="free", seniority="mid", posted_at=now,
                              posted_at_confidence="exact", requirements=req))
    monkeypatch.setattr(fit_score, "load_profiles_for_user", lambda _: [cv])
    monkeypatch.setattr(experience_view, "for_user", lambda _: {"levels": ["mid"]})
    _, extra = feed._personal_candidates(["Software Engineer"], ["software_engineering"],
                                         email, profiles=[cv], source="workday")
    assert [(d["job_id"], d["_duty_match"][0]) for d in extra if "_duty_match" in d] == [
        ("supplement-workday", "direct")]
    assert recall.audit(email, "workday", [])["direct_absent"] >= 1
    audit = recall.audit(email, "workday", [{"source_variants": [{"job_id": "supplement-workday"}]}])
    assert audit["direct_absent"] == 0


def test_high_volume_manager_titles_do_not_starve_older_duties(monkeypatch):
    import time
    from datetime import datetime, timedelta, timezone
    import mongomock
    from services import board_snapshot as bs, job_ingest_worker as worker, job_inventory_service as inv
    db = mongomock.MongoClient().db
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(worker, "REREAD_PER_SHARD", 2)
    for i, title in enumerate(["Assistant Manager (0123)", "Assistant Manager (0456)",
                               "Product Engineer", "Security Specialist, Infrastructure"]):
        db.job_postings.insert_one(dict(
            source_job_id=str(i), title_raw=title, source="career-pages", status="active",
            role_family="security" if i == 3 else "other", body_state="full", cost_class="free",
            first_seen_at=now - timedelta(days=23), locations=[{"country_code": "US"}],
            posted_at=None if i == 3 else now - timedelta(days=i + 1),
            requirements={"extractor_version": inv.EXTRACTOR_VERSION - 1}))
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        d["source_job_id"] for d, title in rows))
    bs._refresh_evidence(db, now, time.monotonic() + 5)
    assert set(seen) == {"2", "3"}
