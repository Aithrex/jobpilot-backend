"""Fit score engine (ADR-002) - one shared, versioned, explainable
candidate-to-job fit score.

Replaces the resume-denominator overlap heuristic in
`services/jd_match_scorer.py`, whose denominator came from the RESUME's own
skill list clamped to [8, 14]. That measured "how much of this resume appears
in this posting" and had only ~15 reachable values.

Here the required-skill denominator comes from the JOB DESCRIPTION. Required
and preferred requirements are separated, skill evidence found inside work or
project history outweighs a bare skills-list mention, experience comes from
dated evidence only, and unknown information stays unknown instead of
failing the candidate.

Displayed alignment components (100 total):

    role / title alignment                25
    required skill coverage               30
    relevant experience and seniority     20
    preferred skills                      10
    domain / industry alignment            5
    location / work-mode compatibility     5
    education / certification / license    5

Hard gates cap (never zero) the final score for a mandatory license, a
security clearance, a work-authorization conflict, a severe experience gap,
an incompatible onsite location, and an unrelated role.

Deterministic and rule based. There is NO Bedrock call anywhere in this
module, so it is safe on the matching request path. `extract_requirements`
is cached in-process by content hash and is also the unit an asynchronous
per-JD extraction job would cache; the request path works correctly without
that job existing.

Freshness, source quality, and employer diversity are deliberately NOT here.
They are ranking concerns and live in the caller (guest_service sorts by
(-score, days_ago)); letting them touch the displayed fit score would make
the number dishonest.

Public API:
    score_one(jd_text=..., title=..., resume_skills=..., resume=..., job=...)
    score_batch(resume, items)
    extract_requirements(jd_text, title)
    FIT_SCORE_VERSION
"""

from __future__ import annotations

import hashlib
import pickle
import zlib
import logging
import os
import html
import re
import threading
from collections import OrderedDict
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from bson import BSON
from bson.errors import BSONError

from services import jd_field_model, jd_level_evidence, jd_profile, role_focus

logger = logging.getLogger(__name__)

FIT_SCORE_VERSION = "fit-v2.29"

# The cliff described below is REAL, and this is how 2.1 crosses it.
#
# `_precomputed_requirements` used to reject any stored profile whose
# `score_version` was not the current string, and `score()` then fell back to
# extracting from the JD body. Inventory rows carry NO body (it lives in S3),
# so the fallback extracted from an empty string, `has_job_requirements` went
# False for every posting at once, and the guest path filtered the entire
# inventory out as evidence-less. A bump was a hard cliff.
#
# What changed in 2.1 is HOW COMPONENTS ARE WEIGHED, not WHAT IS EXTRACTED:
# `extract_requirements` produces the identical dict, field for field. So a
# 2.0 requirements profile is still valid input to a 2.1 scorer, and
# `_COMPATIBLE_REQUIREMENT_VERSIONS` says so explicitly. The 216,687 postings
# carrying a stored `requirements` keep scoring through the deploy with no
# window during which nothing is servable, and
# `scripts/backfill_fit_score_v21.py` re-stamps them at leisure.
#
# The rule this encodes, for the next bump: add to this set when the
# extraction CONTRACT is unchanged; change
# `job_inventory_service.EXTRACTOR_VERSION` (which drives a re-parse through
# the normal crawl) when it is not.
# 2.2 keeps the same contract again. `extract_requirements` still returns the
# identical dict, field for field, so every stored profile remains VALID input
# and nothing becomes unscorable at deploy time.
#
# It is not, however, identical OUTPUT. 2.2 widens `_CLEARANCE_JD` and
# `_WORKAUTH_JD` (see those patterns), so a posting re-extracted under 2.2 can
# set `clearance_required` / `work_authorization_restricted` where the stored
# 2.0/2.1 profile left them False. That is a VALUE change, not a shape change:
# the two flags get MORE accurate on re-extraction and are merely
# under-reported until then, which is the safe direction — a missing flag
# surfaces as "not stated", never as a penalty. A re-extraction backfill is
# therefore worth running and is not required for correctness.
#
# 2.3 keeps the contract again and changes two VALUES, in the direction that
# matters: `required_years` is the posting's HEADLINE requirement (it was the
# smallest number in the body - "5+ years, 2+ with AWS" read 2) and `job_level`
# lets stated years raise a title's band ("Software Engineer II" no longer
# reads entry; "6+ years" is never entry). A stored 2.2 profile is still valid
# input but under-reports both until re-extracted, which
# `job_inventory_service.EXTRACTOR_VERSION` 5 and
# `scripts/rederive_posting_levels.py` do.
#
# 2.4 keeps the contract again. It adds electrical / power-engineering skills
# to `SKILL_LEXICON` and caps technician / support-desk titles at the adjacent
# rung for an engineering-level résumé. Stored 2.3 profiles stay valid input;
# they under-report the new skills until re-extracted, which
# `scripts/reextract_requirements.py` does for the families that use them.
#
# 2.5 keeps the contract and adds the `jd` block (`services/jd_profile.py`). It
# changes two VALUES. `required_degree_level` no longer reads "ms" inside
# "systems" or "bs" inside "jobs": on 309 sampled JDs 83% read as Master's
# required, against 18% with a word boundary. `work_authorization_restricted`
# also reads the sponsorship wording `jd_profile` knows. Stored 2.4 profiles are
# valid input until `EXTRACTOR_VERSION` re-parses them.
#
# 2.6 keeps the contract. `work_mode` is read from statements, not mentions, so
# most postings that used to read `onsite` from "in person" now read `unknown`,
# which scores nothing. Spelled-out years are read, and a preference word only
# moves the number it qualifies.
#
# 2.8 keeps the contract. `required_years` and `work_mode` take a second opinion
# from `jd_field_model`, which reads "Full-time onsite required" and "5+ Years of
# Commercial Banking" where the rules read nothing.
#
# 2.9 keeps the contract. Power-engineering aliases for how resumes phrase the
# studies and drawings ("single-line diagrams", "contingency analysis",
# "transformer modeling"), all onto EXISTING canonical skills, so stored
# requirement profiles already name what they now match.
#
# 2.10 keeps the contract and widens the shared skill dictionary
# (skill-dict-1.0): frameworks, cloud services, AI tooling and practice
# skills the resumes name (46% -> 71% of 1,343 live resume skills read), the
# resume-only exact items (`_RESUME_ITEM_ALIASES`) and the IAM alias that had
# been a backspace. Stored JD profiles are re-read by EXTRACTOR_VERSION 14.
_COMPATIBLE_REQUIREMENT_VERSIONS: frozenset = frozenset(
    {"fit-v2.0", "fit-v2.1", "fit-v2.2", "fit-v2.3", "fit-v2.4", "fit-v2.5", "fit-v2.6",
     "fit-v2.7", "fit-v2.8", "fit-v2.9", "fit-v2.10", "fit-v2.11", "fit-v2.12", "fit-v2.13", "fit-v2.14",
     "fit-v2.15", "fit-v2.16", "fit-v2.17", "fit-v2.18", "fit-v2.19", "fit-v2.20", "fit-v2.21",
     "fit-v2.22", "fit-v2.23", "fit-v2.24", "fit-v2.25", "fit-v2.26", "fit-v2.27", "fit-v2.28",
     FIT_SCORE_VERSION})

# Component maxima. The sum is exactly 100; `test_fit_score_v2` asserts it.
COMPONENT_MAX: Dict[str, int] = {
    "role_alignment": 25,
    "required_skills": 30,
    "experience": 20,
    "preferred_skills": 10,
    "domain": 5,
    "location": 5,
    "education": 5,
}

# Score caps applied when a hard constraint is violated. Caps, not zeros:
# the engine is confident enough to say "this is very unlikely to clear
# screening" and not confident enough to claim certainty about a person.
CONSTRAINT_CAPS: Dict[str, int] = {
    "occupation_evidence": 49,
    "specialty_depth": 79,
    "title_skill": 64,
    "unrelated_role": 30,
    "license_missing": 40,
    "registration_unverified": 64,  # Below "good match" until confirmed.
    "clearance_missing": 40,
    "work_authorization_conflict": 45,
    "severe_experience_gap": 50,
    # A STATED minimum the resume falls short of, below the severe gap above
    # (fit-v2.11). Before these, being 2-4 years short cost at most 13 of the
    # experience component's 20 points, so a 1.5-year resume on a "5+ years"
    # posting could still read 87 "strong match" when every other component
    # was strong. 2026-11-17 production boards: 1,153 of 39,229 cards scored a
    # strong or good match against a minimum 2+ years above the resume.
    # Two or more years short: at most a "possible match". More than one: never
    # "strong". Only a number the posting states - a level-implied minimum is a
    # guess and stays a component penalty.
    "experience_short": 64,
    "experience_stretch": 79,
    "location_incompatible": 60,
    # Not a judgement about the candidate: the resume yielded no readable
    # skill evidence at all, so required-skill coverage cannot be assessed
    # and any number we printed would be invented. The product surfaces this
    # as the honest "low signal resume" state rather than a fake match.
    "insufficient_resume_evidence": 20,
    # The MIRROR of the above, on the job side. A posting whose body could not
    # be read yields no requirements, and absent requirements earn NEUTRAL
    # credit in every component (60% of skills, domain and education), so a
    # body-less row scored 72 "good match" against a resume it had literally
    # never been compared to. That is the single most damaging failure this
    # engine can produce: a confident number attached to no evidence, sitting
    # in a guest's top five next to real matches. Capped into "weak match" so
    # it can still be browsed but can never outrank a posting we actually read,
    # and never reads as a "possible match" (>=50) it has no evidence to claim.
    "insufficient_job_requirements": 40,
}

# ---------------------------------------------------------------------------
# Eligibility is SEPARATE from the score, and is not a second score.
#
# A hard requirement is not a preference expressed strongly. A role that
# demands an active RN licence is not 40% reachable by someone without one; it
# is not reachable. Before 2.1 those were score CAPS, which put them on the
# same axis as skill overlap and let a strong-on-paper candidate out-rank a
# qualified one. Now they answer a different question, in a different field.
#
# The gate only ever fires on a KNOWN mismatch. "The résumé does not mention a
# clearance" is not a mismatch, it is silence, and silence is `unknown` — it
# surfaces as a requirement the reader can check for themselves and costs
# nothing.
ELIGIBLE = "eligible"
INELIGIBLE = "ineligible"
NOT_SCORED = "not_scored"

BANDS: Sequence[Tuple[int, str]] = (
    (80, "strong match"),
    (65, "good match"),
    (50, "possible match"),
    (35, "weak match"),
    (0, "unlikely match"),
)


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_QUOTES = {ord("‘"): "'", ord("’"): "'", ord("“"): '"', ord("”"): '"'}
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RUN = re.compile(r"  |[\t\r\f\v]|\n\n")


def _norm(text: Any) -> str:
    """Lowercase, de-tag, and fold unicode dashes/quotes. Newlines survive:
    section detection needs them."""
    s = str(text or "")
    # Decode entities BEFORE stripping tags (an encoded "&lt;p&gt;" is a tag).
    # Workday serves descriptions entity-encoded - "8&#43; years", "C&#43;&#43;"
    # - and decoding was missing: sampled 2026-10-03, 62% of Workday bodies
    # were encoded and the years reading moved for 22% of Workday postings.
    if "&" in s:
        s = html.unescape(s)
    if "<" in s and ">" in s:
        s = _TAG_RE.sub("\n", s)
    if not s.isascii():
        s = s.translate(_DASHES).translate(_QUOTES)
    s = s.lower()
    if not _SPACE_RUN.search(s):
        return s
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n{2,}", "\n", s)


def content_hash(jd_text: Any, title: Any = "") -> str:
    """Stable id for a job description. The cache key an asynchronous
    requirement-extraction job would use, exposed so callers can store it."""
    blob = (str(title or "") + "\x00" + str(jd_text or "")).encode("utf-8", "replace")
    return hashlib.sha1(blob).hexdigest()


# ---------------------------------------------------------------------------
# Skill lexicon
#
# Canonical name -> alias regex fragments. Aliases are matched as one big
# alternation in a single pass, so cost is O(text) and not O(text * lexicon).
# Coverage spans technical AND nontechnical work on purpose: a nurse or a
# paralegal must not fall through to an empty requirement set (which would
# then be scored as "unknown" and flatten the whole scale).
# ---------------------------------------------------------------------------

SKILL_LEXICON: Dict[str, List[str]] = {
    # Coding systems and duties, never a claim of professional licensure.
    "icd-10-cm": ["icd-10-cm", "icd-10 cm", "icd 10 cm", "icd10cm"],
    "icd-10-pcs": ["icd-10-pcs", "icd-10 pcs", "icd 10 pcs", "icd10pcs"],
    "icd-10": ["icd-10", "icd 10", "icd10"],
    "hcpcs": ["hcpcs", "healthcare common procedure coding system"],
    "medical coding": ["medical coding", "inpatient coding", "outpatient coding"],
    "coding audits": ["coding audit", "coding audits", "medical coding audits", "coding compliance"],
    "medical terminology": ["medical terminology"],
    "cpt coding": ["current procedural terminology"],
    "drg coding": ["ms-drg", "ms-drgs", "diagnosis related groups", "diagnosis-related groups"],
    "hcc coding": ["hierarchical condition categories", "hierarchical condition category"],
    # --- programming languages -------------------------------------------
    "python": ["python"],
    "java": ["java"],
    "javascript": ["javascript", "java script"],
    "typescript": ["typescript"],
    "go": ["golang"],  # bare "go" handled by _SHORT_SKILLS
    "rust": ["rust"],
    "c++": [r"c\+\+", "cpp"],
    "c#": [r"c#", r"\.net", "dotnet"],
    "ruby": ["ruby"],
    "php": ["php"],
    "swift": ["swift"],
    "kotlin": ["kotlin"],
    "scala": ["scala"],
    "perl": ["perl"],
    "matlab": ["matlab"],
    "sql": ["sql", "t-sql", "pl/sql", "window functions", "common table expressions",
            "query optimization", "query tuning", "stored procedures"],
    "bash": ["bash", "shell scripting", "shell script"],
    "vba": ["vba", "visual basic"],
    # --- web / frontend ---------------------------------------------------
    "react": ["react", "react.js", "reactjs"],
    "angular": ["angular", "angularjs"],
    "vue": ["vue", "vue.js", "vuejs"],
    "node.js": ["node.js", "nodejs", "node js"],
    "html": ["html", "html5"],
    "css": ["css", "css3", "sass", "scss", "tailwind"],
    "next.js": ["next.js", "nextjs"],
    "graphql": ["graphql"],
    "rest api": ["rest api", "restful", "rest apis", "rest services"],
    # --- data / backend ---------------------------------------------------
    "postgresql": ["postgresql", "postgres"],
    "mysql": ["mysql", "mariadb"],
    "mongodb": ["mongodb", "mongo"],
    "redis": ["redis"],
    "elasticsearch": ["elasticsearch", "opensearch"],
    "spark": ["spark", "pyspark"],
    "hadoop": ["hadoop", "hive"],
    "kafka": ["kafka"],
    "airflow": ["airflow"],
    "dbt": ["dbt"],
    "snowflake": ["snowflake"],
    "etl": ["etl", "elt", "data pipelines", "data pipeline"],
    "data modeling": ["data modeling", "data modelling", "dimensional modeling"],
    "data warehouse": ["data warehouse", "data warehousing", "redshift", "bigquery"],
    # --- cloud / infra ----------------------------------------------------
    "aws": ["aws", "amazon web services",
            # Services named without "AWS" in front: a resume that lists "S3,
            # EC2, CloudFormation" and a JD asking for them both mean AWS.
            "amazon s3", "aws s3", "ec2", "amazon ec2", "cloudformation", "cloudwatch",
            "aws lambda", "amazon ecs", "aws ecs",
            "amazon rds", "aws rds", "aws glue", "amazon kinesis", "aws kinesis",
            "eventbridge", "step functions", "amazon sqs", "aws sqs", "amazon sns",
            "route 53", "amazon bedrock", "aws bedrock", "aws cdk", "aws iam"],
    "azure": ["azure", "azure data factory", "azure synapse", "azure devops",
              "azure functions", "cosmos db", "cosmosdb", "event hubs"],
    "gcp": ["gcp", "google cloud", "google cloud platform", "cloud pub/sub",
            "google pub/sub", "vertex ai", "cloud run"],
    "docker": ["docker", "containerization", "containerisation"],
    "kubernetes": ["kubernetes", "k8s", "helm chart", "helm charts", "openshift",
                   "eks", "amazon eks", "aws eks", "aks", "azure kubernetes service", "gke"],
    "terraform": ["terraform"],
    "ci/cd": ["ci/cd", "cicd", "continuous integration", "continuous delivery",
              "jenkins", "github actions", "gitlab ci"],
    "linux": ["linux", "unix"],
    "git": ["git", "github", "gitlab", "version control"],
    "microservices": ["microservices", "microservice"],
    "serverless": ["serverless", "lambda functions", "azure functions", "cloud functions"],
    "monitoring": ["monitoring", "observability", "datadog", "prometheus", "grafana",
                   "opentelemetry", "distributed tracing", "elk stack", "kibana",
                   "new relic", "dynatrace", "appdynamics", "monitor application performance"],
    # --- data science / ml ------------------------------------------------
    "machine learning": ["machine learning", "ml models", "feature engineering",
                         "supervised learning", "unsupervised learning",
                         "predictive modeling", "predictive modelling",
                         "linear regression", "logistic regression", "k-means",
                         "random forest", "random forests", "dbscan"],
    "deep learning": ["deep learning", "neural networks", "neural network",
                      "convolutional neural networks", "cnns", "rnns", "lstm", "lstms"],
    "nlp": ["nlp", "natural language processing"],
    "pytorch": ["pytorch"],
    "tensorflow": ["tensorflow", "keras"],
    "scikit-learn": ["scikit-learn", "sklearn"],
    "pandas": ["pandas", "numpy"],
    "statistics": ["statistics", "statistical analysis", "statistical modeling",
                   "hypothesis testing", "regression analysis", "statsmodels",
                   "exploratory data analysis"],
    "a/b testing": ["a/b testing", "ab testing", "experimentation"],
    "data visualization": ["data visualization", "data visualisation", "tableau",
                           "power bi", "powerbi", "looker"],
    # --- semiconductor / hardware ----------------------------------------
    #
    # `semiconductor_hardware` is a CORE family in `tech_taxonomy` — the
    # default search returns every ASIC, RTL, verification, firmware, analog,
    # RF, EDA and photonics role — and this lexicon contained NOT ONE of its
    # words. Measured on the domain eval: a senior ASIC designer's résumé
    # yielded zero readable skills, tripped `insufficient_resume_evidence`,
    # and scored 20 against EVERY job including their own discipline. The
    # engine was not ranking those candidates badly; it could not read them at
    # all, and the cap it applied was the honest answer to a question it
    # should never have had to ask.
    "verilog": ["verilog", "systemverilog", "system verilog"],
    "vhdl": ["vhdl"],
    # Multi-word forms only. A bare "rtl" collides with the FRONTEND meaning
    # (right-to-left), and a React posting that mentions "RTL support" would
    # otherwise acquire a silicon-design requirement its candidates cannot
    # cover.
    "rtl design": ["rtl design", "rtl coding", "rtl development",
                   "rtl verification", "rtl engineer", "rtl to gdsii",
                   "register transfer level", "synthesizable rtl"],
    "uvm": ["uvm", "universal verification methodology", "constrained random"],
    "design verification": ["design verification", "functional coverage",
                            "formal verification", "assertion based verification"],
    "synthesis": ["logic synthesis", "design compiler", "genus", "synthesis"],
    "timing closure": ["timing closure", "static timing analysis",
                       "physical design", "place and route"],
    "asic": ["asic", "soc design", "tapeout", "tape out"],
    "fpga": ["fpga", "xilinx", "altera", "vivado", "quartus"],
    "analog design": ["analog design", "mixed signal", "mixed-signal",
                      "analog layout", "spice simulation"],
    "rf engineering": ["rf design", "rf engineering", "radio frequency",
                       "antenna design", "microwave"],
    "semiconductor process": ["photolithography", "wafer fab", "etch process",
                              "thin film deposition", "yield analysis"],
    "signal integrity": ["signal integrity", "power integrity"],
    "pcb design": ["pcb design", "schematic capture", "altium", "cadence allegro"],
    # --- embedded ---------------------------------------------------------
    "embedded c": ["embedded c", "bare metal", "baremetal"],
    "rtos": ["rtos", "freertos", "zephyr", "real time operating system"],
    "firmware": ["firmware", "microcontroller", "microcontrollers", "bootloader", "board bring-up", "board bringup"],
    "device drivers": ["device driver", "device drivers", "kernel driver"],
    "embedded protocols": ["i2c", "spi", "uart", "can bus", "modbus", "mqtt"],
    "hardware debug": ["oscilloscope", "logic analyzer", "logic analyser",
                       "jtag", "in-circuit"],
    # --- electrical / power engineering (fit-v2.4) ------------------------
    # The lexicon had MATLAB and nothing else a power engineer writes. A live
    # electrical-power graduate's résumé read as nearly skill-less, her best
    # matches topped out in the 70s against 97 for software users, and the
    # required-skills component could not tell an Electrical Engineer
    # requisition from a field-service or IT-support one (2026-10-21).
    #
    # Collisions avoided on purpose, because a lexicon entry fires on EVERY
    # posting: bare "relay" is the GraphQL client, bare "plc" is a company
    # suffix ("Barclays PLC"), bare "transformer(s)" is the ML model, "p&c" is
    # property-and-casualty insurance and "ems" is emergency medical services.
    # Each is therefore matched only in a multi-word form that cannot mean
    # anything else.
    "power systems analysis": ["power systems analysis", "power system analysis",
                               "power flow", "load flow", "power system studies",
                               "power systems studies", "power system modeling",
                               # How resumes actually phrase the studies (2026-11-03:
                               # 4 of 26 listed skills read on a live power résumé).
                               "electrical load analysis", "electrical load calculation",
                               "electrical load calculations", "contingency analysis",
                               "transient stability", "stability studies",
                               "transmission system modeling", "transmission planning",
                               "reactive power compensation"],
    "short circuit analysis": ["short circuit analysis", "short-circuit analysis",
                               "short circuit studies", "fault analysis"],
    "arc flash": ["arc flash", "arc-flash", "incident energy analysis", "ieee 1584"],
    "protection and control": ["protection and control", "protective relaying",
                               "relay settings", "relay coordination",
                               "protection coordination", "protection schemes"],
    "substation design": ["substation design", "substation engineering", "substation",
                          "substations"],
    "etap": ["etap"],
    "pscad": ["pscad", "emtp"],
    "pss/e": ["pss/e", "psse", "pss e"],
    "powerworld": ["powerworld", "power world simulator"],
    "skm": ["skm power tools", "skm powertools"],
    "easypower": ["easypower"],
    "cyme": ["cyme", "cymdist"],
    "scada": ["scada"],
    "plc programming": ["plc programming", "programmable logic controller",
                        "programmable logic controllers", "ladder logic",
                        "allen bradley", "allen-bradley", "rslogix", "studio 5000"],
    "autocad": ["autocad", "autocad electrical", "autodesk autocad"],
    "microstation": ["microstation"],
    "revit": ["revit"],
    "simulink": ["simulink"],
    "labview": ["labview"],
    "power electronics": ["power electronics", "inverter design", "converter design",
                          "dc-dc converter", "dc dc converter", "motor drives"],
    "renewable energy": ["renewable energy", "solar pv", "photovoltaic",
                         "wind energy", "battery energy storage", "bess",
                         "energy storage systems"],
    "grid interconnection": ["grid interconnection", "interconnection studies",
                             "generator interconnection", "der interconnection"],
    "electrical design": ["electrical design", "one-line diagram", "one line diagram",
                          "single line diagram", "single-line diagram",
                          "one-line diagrams", "one line diagrams",
                          "single line diagrams", "single-line diagrams",
                          "panel schedules", "branch circuit", "branch circuits",
                          "power distribution design", "power distribution systems",
                          "feeder sizing", "conductor sizing", "voltage drop",
                          "electrical drawings", "wiring diagrams"],
    "electrical codes": ["national electrical code", "nfpa 70", "nfpa 70e", "nesc",
                         "nfpa standards", "ieee standards"],
    "transformer design": ["transformer design", "power transformers",
                           "transformer modeling", "transformer modelling",
                           "transformer sizing", "distribution transformers"],
    "switchgear": ["switchgear", "switchboards", "motor control centers",
                   "motor control center"],
    "high voltage": ["high voltage", "medium voltage", "low voltage design"],
    "circuit design": ["circuit design", "circuit analysis", "circuit simulation",
                       "ltspice", "pspice", "multisim"],
    "distribution planning": ["distribution planning", "distribution system planning",
                              "transmission planning", "feeder design"],
    # --- robotics ---------------------------------------------------------
    "ros": ["ros", "ros2", "robot operating system"],
    "slam": ["slam", "simultaneous localization", "localization and mapping"],
    "motion planning": ["motion planning", "path planning", "trajectory optimization",
                        "trajectory planning"],
    "sensor fusion": ["sensor fusion", "kalman filter", "extended kalman",
                      "state estimation"],
    "computer vision": ["computer vision", "opencv", "optical character recognition", "image processing",
                        "object detection", "point cloud"],
    "control systems": ["control systems", "pid control", "model predictive control",
                        "closed loop control"],
    "lidar": ["lidar", "radar", "imu", "depth camera"],
    # --- gaming -----------------------------------------------------------
    "game engine": ["game engine", "unreal engine", "unreal", "unity3d", "unity engine",
                    "godot", "cryengine"],
    "graphics programming": ["graphics programming", "rendering pipeline",
                             "shader", "shaders", "hlsl", "glsl", "directx",
                             "vulkan", "opengl"],
    "gameplay programming": ["gameplay programming", "gameplay systems",
                             "animation system", "game physics"],
    "performance profiling": ["performance profiling", "frame budget",
                              "cpu profiling", "gpu profiling", "renderdoc",
                              "profiling", "flame graph"],
    # --- quantum ----------------------------------------------------------
    #
    # Added with `tech-tax-1.2.0`, which introduced `quantum_software`,
    # `quantum_hardware`, `quantum_control` and `cryogenic_systems` on live
    # evidence. A taxonomy that can classify a quantum posting and a scorer
    # that cannot read a quantum résumé is half a feature.
    "quantum computing": ["quantum computing", "quantum information",
                          "quantum algorithms", "qubit", "qubits"],
    "quantum sdk": ["qiskit", "cirq", "pennylane", "braket", "quantum sdk"],
    "quantum error correction": ["quantum error correction", "surface code",
                                 "logical qubit", "qec"],   # was "\\bqec\\b" in a plain string: a backspace
    "quantum control": ["pulse level", "pulse-level", "qubit control",
                        "quantum control", "cryo cmos"],
    "cryogenics": ["cryogenic", "cryogenics", "dilution refrigerator",
                   "cryostat", "superconducting circuit"],
    # --- compilers / systems ---------------------------------------------
    "compilers": ["compiler", "compilers", "llvm", "compiler code generation",
                  "transpiler", "intermediate representation"],
    "ai agents": ["ai agents", "ai agent", "agentic ai", "agentic workflows", "agentic systems",
                  "agent harness", "multi-agent systems", "multi-agent", "pydantic ai"],
    "distributed systems": ["distributed systems", "distributed backend systems", "distributed applications",
                            "consensus", "raft protocol",
                            "sharding", "replication"],
    # --- ml platform ------------------------------------------------------
    "mlops": ["mlops", "mlflow", "kubeflow", "sagemaker pipelines", "tensorboard", "llmops", "model serving", "feature store",
              "model registry", "model monitoring"],
    "llm": ["llm", "large language model", "large language models",
            "transformers", "fine tuning", "fine-tuning", "rag",
            "retrieval augmented"],
    # --- security engineering --------------------------------------------
    "threat modeling": ["threat modeling", "threat modelling", "attack surface",
                        "security design review", "secure design review"],
    "owasp": ["owasp", "sast", "dast", "static analysis security",
              "dependency scanning", "secure code review"],
    "cryptography": ["cryptography", "cryptographic", "key management",
                     "pki", "tls", "encryption at rest"],
    "iam": ["identity and access management", "iam", "oauth", "saml",
            "single sign on", "sso"],
    # --- mobile -----------------------------------------------------------
    "ios": ["ios development", "swiftui", "uikit", "xcode"],
    "android": ["android development", "jetpack compose", "android sdk"],
    # --- accessibility / frontend quality ---------------------------------
    "accessibility": ["accessibility", "wcag", "aria", "screen reader",
                      "a11y"],
    # --- qa / security ----------------------------------------------------
    "automated testing": ["automated testing", "test automation", "selenium",
                          "cypress", "playwright", "unit testing", "pytest"],
    "manual testing": ["manual testing", "exploratory testing", "test cases"],
    "penetration testing": ["penetration testing", "pen testing", "ethical hacking"],
    "siem": ["siem", "splunk", "security monitoring"],
    "incident response": ["incident response", "threat detection", "production incidents"],
    "compliance": ["compliance", "soc 2", "iso 27001", "hipaa", "gdpr", "pci dss"],
    # --- product / process ------------------------------------------------
    "agile": ["agile", "scrum", "kanban", "sprint planning"],
    "jira": ["jira", "confluence"],
    "roadmapping": ["roadmap", "roadmapping", "product strategy"],
    "stakeholder management": ["stakeholder management", "stakeholder communication",
                               "cross functional", "cross-functional"],
    "requirements gathering": ["requirements gathering", "requirement analysis",
                               "business requirements", "user stories"],
    "project management": ["project management", "program management",
                           "project planning", "pmp"],
    "process improvement": ["process improvement", "continuous improvement",
                            "lean", "six sigma"],
    "supplier quality": ["supplier quality", "supplier quality assurance"],
    "ppap": ["ppap", "production part approval process"],
    "apqp": ["apqp", "advanced product quality planning"],
    "statistical process control": ["statistical process control", "spc"],
    "process engineering": ["process engineering", "process engineer"],
    "manufacturing engineering": ["manufacturing engineering", "manufacturing engineer"],
    "chemical processing": ["chemical processing"],
    "thin film coatings": ["thin film coatings", "thin-film coatings"],
    "sem/eds": ["sem/eds", "sem-edx", "sem/edx", "sem-eds", "scanning electron microscopy"],
    "gd&t": ["gd&t", "geometric dimensioning and tolerancing"],
    # --- design -----------------------------------------------------------
    "figma": ["figma", "sketch app"],
    "user research": ["user research", "usability testing", "user interviews"],
    "wireframing": ["wireframing", "wireframes", "prototyping"],
    "adobe creative suite": ["photoshop", "illustrator", "indesign", "adobe creative"],
    # --- healthcare / nursing --------------------------------------------
    "patient care": ["patient care", "direct patient care", "bedside care"],
    "patient assessment": ["patient assessment", "clinical assessment", "patient triage", "clinical triage"],
    "medication administration": ["medication administration", "medication management",
                                  "iv therapy", "administering medication"],
    "electronic health records": ["electronic health record", "electronic health records",
                                  "ehr", "emr", "epic systems", "cerner"],
    "care planning": ["care plan", "care planning", "discharge planning"],
    "wound care": ["wound care", "wound management"],
    "acls": ["acls", "advanced cardiac life support"],
    "bls": ["bls", "basic life support", "cpr certification"],
    "infection control": ["infection control", "sterile technique", "aseptic technique"],
    "vital signs": ["vital signs", "vitals monitoring"],
    "phlebotomy": ["phlebotomy", "venipuncture", "blood draw"],
    "hipaa compliance": ["hipaa compliance", "patient privacy", "patient confidentiality"],
    "clinical documentation": ["clinical documentation", "charting", "nursing notes"],
    # --- accounting / finance --------------------------------------------
    "general ledger": ["general ledger", "journal entries", "gl accounting"],
    "accounts payable": ["accounts payable", "ap processing"],
    "accounts receivable": ["accounts receivable", "ar processing", "collections"],
    "month-end close": ["month end close", "month-end close", "period close",
                        "closing process"],
    "bank reconciliation": ["bank reconciliation", "account reconciliation",
                            "reconciliations"],
    "financial reporting": ["financial reporting", "financial statements",
                            "balance sheet", "income statement"],
    "gaap": ["gaap", "us gaap", "ifrs"],
    "tax preparation": ["tax preparation", "tax returns", "tax filings", "tax compliance"],
    "auditing": ["auditing", "internal audit", "external audit", "audit support"],
    "budgeting": ["budgeting", "budget preparation", "forecasting", "variance analysis"],
    "payroll": ["payroll", "payroll processing"],
    "quickbooks": ["quickbooks"],
    "sap": ["sap", "netsuite", "oracle financials", "erp system"],
    "excel": ["excel", "microsoft excel", "power query", "spreadsheets", "pivot tables", "vlookup"],
    "accounts analysis": ["financial analysis", "cost analysis", "profitability analysis"],
    # --- education / teaching --------------------------------------------
    "lesson planning": ["lesson plan", "lesson planning", "instructional planning"],
    "classroom management": ["classroom management", "behavior management",
                             "behaviour management"],
    "curriculum development": ["curriculum development", "curriculum design",
                               "curriculum planning"],
    "differentiated instruction": ["differentiated instruction", "differentiation",
                                   "individualized instruction"],
    "student assessment": ["student assessment", "formative assessment",
                           "summative assessment", "grading"],
    "iep": ["iep", "individualized education program", "special education"],
    "parent communication": ["parent communication", "parent teacher",
                             "family engagement"],
    "classroom technology": ["google classroom", "smartboard", "learning management system",
                             "blackboard", "canvas lms"],
    # --- legal ------------------------------------------------------------
    "legal research": ["legal research", "case research", "westlaw", "lexisnexis"],
    "document review": ["document review", "discovery review", "e-discovery",
                        "ediscovery"],
    "legal drafting": ["legal drafting", "drafting pleadings", "drafting contracts",
                       "drafting motions", "legal writing"],
    "case management": ["case management", "docketing", "case files"],
    "litigation support": ["litigation support", "trial preparation", "trial prep"],
    "contract review": ["contract review", "contract administration",
                        "contract negotiation"],
    "regulatory filings": ["regulatory filings", "court filings", "filing motions"],
    # --- hr / recruiting --------------------------------------------------
    "recruiting": ["recruiting", "recruitment", "talent acquisition", "sourcing candidates"],
    "onboarding": ["onboarding", "new hire orientation"],
    "employee relations": ["employee relations", "employee engagement",
                           "performance management"],
    "hris": ["hris", "workday hcm", "adp", "bamboohr"],
    "benefits administration": ["benefits administration", "open enrollment"],
    # --- sales / marketing / support -------------------------------------
    "crm": ["crm", "salesforce", "hubspot"],
    "sales strategy": ["sales strategy", "sales strategies", "sales and servicing strategy"],
    "sales calls": ["sales calls", "sales call", "outbound sales calls"],
    "competitive analysis": ["competitive analysis", "competitor analysis"],
    "territory management": ["territory management", "sales territory management"],
    "sales pipeline": ["sales pipeline", "sales pipeline management"],
    "upselling": ["upselling", "up-selling", "upsell", "up-sell"],
    "lead generation": ["lead generation", "prospecting", "cold calling", "outbound sales"],
    "account management": ["account management", "client relationship", "client relationships",
                           "customer success"],
    "seo": ["seo", "search engine optimization", "sem"],
    "content marketing": ["content marketing", "content strategy", "copywriting"],
    "social media": ["social media", "social channels"],
    "email marketing": ["email marketing", "marketing automation", "marketo", "mailchimp"],
    "google analytics": ["google analytics", "web analytics"],
    "customer service": ["customer service", "customer support", "client service",
                         "help desk"],
    "conflict resolution": ["conflict resolution", "de-escalation", "de escalation"],
    # --- operations / trades ---------------------------------------------
    "inventory management": ["inventory management", "inventory control", "stock control"],
    "supply chain": ["supply chain", "procurement", "vendor management", "logistics"],
    "scheduling": ["scheduling", "shift scheduling", "staff scheduling"],
    "quality control": ["quality control", "quality assurance", "qa inspection"],
    "safety compliance": ["safety compliance", "osha", "workplace safety",
                          "safety protocols"],
    "equipment maintenance": ["equipment maintenance", "preventive maintenance",
                              "troubleshooting equipment"],
    "forklift": ["forklift", "pallet jack"],
    "blueprint reading": ["blueprint reading", "read blueprints", "schematics"],
    # --- frameworks, platforms and practice (skill-dict-1.0, 2026-11-03) --
    # Read on all 28 live resumes, the scorer recognised 647 of 1,343 listed
    # skills (48%): Spring Boot, FastAPI, Flask, Django, LangChain, Hugging
    # Face, JWT, S3 ... none existed, so a JD asking for Spring Boot and a
    # resume holding it matched on nothing. Every alias here is a form that
    # cannot mean anything else in a JD: bare "spring" (Spring 2027), "express"
    # (American Express), "lambda", "iam" stay out, and resume ITEMS that are
    # exactly those words are read by `_RESUME_ITEM_ALIASES` instead.
    "spring boot": ["spring boot", "springboot", "spring framework", "spring mvc",
                    "spring cloud", "spring data", "spring data jpa", "spring security",
                    "spring webflux", "reactive spring"],
    "fastapi": ["fastapi"],
    "flask": ["flask"],
    "django": ["django", "django rest framework"],
    "express.js": ["express.js", "expressjs", "express js"],
    "redux": ["redux", "redux toolkit"],
    "hibernate": ["hibernate", "jpa"],
    "asp.net": ["asp.net", "asp.net core", "asp.net mvc", "asp.net web api",
                "entity framework", "entity framework core", "ef core", "blazor"],
    "langchain": ["langchain", "lang chain", "langgraph", "llamaindex", "llama index",
                  "crewai", "autogen", "langflow", "semantic kernel"],
    "hugging face": ["hugging face", "huggingface", "bert", "roberta"],
    "vector databases": ["vector database", "vector databases", "vector search",
                         "vector store", "pinecone", "faiss", "pgvector", "chromadb",
                         "chroma db", "weaviate", "milvus", "vector embeddings"],
    "xgboost": ["xgboost", "lightgbm", "catboost"],
    "databricks": ["databricks", "delta lake", "medallion architecture"],
    "firebase": ["firebase"],
    "flutter": ["flutter"],
    "message queues": ["rabbitmq", "activemq", "celery", "message queue", "message queues",
                       "message broker", "event-driven architecture",
                       "event driven architecture"],
    "authentication": ["jwt", "json web token", "json web tokens", "oauth2", "oauth 2.0",
                       "openid connect", "rbac", "role-based access control",
                       "role based access control"],
    "software testing": ["software testing", "software system testing", "regression testing",
                         "regression tests", "regression test plans"],
    "performance testing": ["load testing", "performance tests", "load tests", "load test plans",
                            "load and acceptance test plans"],
    "unit testing": ["junit", "jest", "mockito", "vitest", "mocha", "integration testing",
                     "test-driven development", "test driven development", "unit tests"],
    "api testing": ["postman", "api testing", "supertest", "rest-assured"],
    "data structures & algorithms": ["data structures", "data structures and algorithms",
                                     "data structures & algorithms", "algorithms and data structures"],
    "object-oriented design": ["object-oriented design", "object oriented design",
                               "object-oriented programming", "object oriented programming",
                               "oop", "design patterns"],
    # Bare "system design" is HVAC, controls and instructional design as often
    # as software (206 non-tech JDs in 30k): only the software forms.
    "system design": ["software system design", "distributed system design",
                      "large-scale system design", "scalable systems",
                      "high-level design", "low-level design"],
    "sdlc": ["sdlc", "software development life cycle", "software development lifecycle"],
    "code review": ["code review", "code reviews"],
    "workday hcm": ["workday hcm", "core hcm", "workday studio", "workday integrations",
                    "workday security", "workday reporting"],
    "c": ["c programming", "c language", "ansi c"],   # bare "c": _SHORT_SKILLS
    # --- universal --------------------------------------------------------
    "communication": ["communication skills", "written communication",
                      "verbal communication", "strong communicator"],
    "teamwork": ["teamwork", "team player", "collaborative"],
    "problem solving": ["problem solving", "problem-solving", "analytical thinking",
                        "critical thinking"],
    "time management": ["time management", "prioritization", "meeting deadlines"],
    "leadership": ["leadership", "team leadership", "mentoring", "coaching team"],
    "training": ["training staff", "staff training", "employee training"],
    "microsoft office": ["microsoft office", "ms office", "word and excel", "outlook"],
    "data entry": ["data entry", "record keeping", "recordkeeping"],
    "reporting": ["reporting", "report preparation", "dashboards"],
    "documentation": ["documentation", "technical writing", "sop"],
    "bilingual": ["bilingual", "spanish speaking", "fluent in spanish"],
}

# The old query guard changed periods to underscores in stored skill values.
# Only reverse known canonical names. Unrelated underscores remain meaningful.
LEGACY_SKILL_NAMES = {name.replace(".", "_"): name for name in SKILL_LEXICON if "." in name}


def canonical_stored_skill(value: str) -> str:
    return LEGACY_SKILL_NAMES.get(value, value)


# Ultra-short skills cannot use plain word boundaries ("go" is in "go to
# market", "r" is everywhere). They are matched only next to a domain cue.
_CODE_CUE = re.compile(r"\b(?:icd[ -]?10|hcpcs|medical coding|procedure codes?|medical billing|"
                       r"coding guidelines|inpatient coding|risk adjustment|coding audits?|modifiers?)\b")
_SHORT_SKILLS: Dict[str, Tuple[re.Pattern, re.Pattern]] = {
    "cpt coding": (re.compile(r"\bcpt\b"), _CODE_CUE),
    "hcc coding": (re.compile(r"\bhccs?\b"), re.compile(_CODE_CUE.pattern + r"|\bhcc coding\b")),
    "drg coding": (re.compile(r"\bdrgs?\b"), re.compile(_CODE_CUE.pattern + r"|\bdrg (?:coding|validation)\b")),
    "patient assessment": (
        re.compile(r"\btriage\b"),
        re.compile(r"\b(?:patients?|nurs(?:e|ing)|emergency room|emergency department|clinical care|vital signs)\b"),
    ),
    "go": (
        re.compile(r"(?<![A-Za-z0-9_])go(?![A-Za-z0-9_])"),
        re.compile(r"(program|language|develop|engineer|backend|back end|"
                   r"python|java|rust|scala|kotlin|c\+\+|microservice|/|,)"),
    ),
    # "C" beside C++, firmware or embedded work is the language; "C-suite",
    # "Grade C" and "Vitamin C" carry no such cue.
    "c": (
        # Not after "." or "/": "8 U.S.C. 1324b" and CNC "N/C programming".
        re.compile(r"(?<![A-Za-z0-9_./])c(?![A-Za-z0-9_+#\-.])"),
        re.compile(r"(c\+\+|embedded|firmware|microcontroller|rtos|assembly|"
                   r"programming|python|java|rust|kernel|linux)"),
    ),
    "r": (
        re.compile(r"(?<![A-Za-z0-9_])r(?![A-Za-z0-9_])"),
        re.compile(r"(python|sas|spss|stata|statistic|matlab|analytics|/|,)"),
    ),
}
_SHORT_WINDOW = 40


#: A resume SKILL ITEM that is exactly one of these words names the skill:
#: inside a skills list "C", "Go" and "Spring" can mean nothing else, while
#: in a JD's running text they can ("Spring 2027 internship", "C-suite").
#: Read only by `resume_item_skills`, never by `find_skills`.
_RESUME_ITEM_ALIASES: Dict[str, str] = {
    "c": "c", "go": "go", "r": "r", "spring": "spring boot", "express": "express.js",
    "node": "node.js", "s3": "aws", "ec2": "aws", "lambda": "serverless", "glue": "aws",
    "iam": "iam", "vpc": "aws", "rds": "aws", "sqs": "aws", "kinesis": "aws",
    "word": "microsoft office", "powerpoint": "microsoft office", "rest": "rest api",
    "llms": "llm", "gen ai": "llm", "genai": "llm", "generative ai": "llm",
    "agentic ai": "llm", "prompt engineering": "llm", "openai": "llm", "claude": "llm",
    "matplotlib": "data visualization", "seaborn": "data visualization",
    "plotly": "data visualization", "d3.js": "data visualization",
    "algorithms": "data structures & algorithms", "dsa": "data structures & algorithms",
    "unit testing": "unit testing", "pytest": "unit testing",
    "ctes": "sql", "embeddings": "llm", "claude code": "llm", "cursor": "llm",
    "agentic workflows": "llm", "model context protocol (mcp)": "llm", "mcp": "llm",
    "langsmith": "langchain",
}


def resume_item_skills(items) -> Set[str]:
    """Canonical skills named by a resume's skill ITEMS: each item's exact
    form first (`_RESUME_ITEM_ALIASES`, the bare canonical name), then
    whatever the shared lexicon reads inside it."""
    out: Set[str] = set()
    for item in items or []:
        raw = str(item or "")
        key = " ".join(_norm(raw).split()).strip(" .;:")
        if key in _RESUME_ITEM_ALIASES:
            out.add(_RESUME_ITEM_ALIASES[key])
        elif key in SKILL_LEXICON:
            out.add(key)
        out.update(find_skills(raw))
    return out


def _compile_lexicon() -> Tuple[re.Pattern, Dict[str, str]]:
    alias_to_canon: Dict[str, str] = {}
    for canon, aliases in SKILL_LEXICON.items():
        for alias in aliases:
            alias_to_canon.setdefault(alias, canon)
    # Longest first so "data warehouse" wins over "data" style prefixes.
    ordered = sorted(alias_to_canon, key=len, reverse=True)
    body = "|".join(a if _looks_like_regex(a) else re.escape(a) for a in ordered)
    pattern = re.compile(r"(?<![A-Za-z0-9_])(?:" + body + r")(?![A-Za-z0-9_])")
    return pattern, alias_to_canon


def _looks_like_regex(alias: str) -> bool:
    """Aliases carrying their own escaping (c\\+\\+, \\.net) are passed through."""
    return "\\" in alias


def _alias_lookup(alias_to_canon: Dict[str, str]) -> Dict[str, str]:
    """Match text -> canonical, with the regex-escaped aliases resolved to the
    literal string the scanner will actually produce.

    `\\b` is stripped BEFORE the backslashes are, and that ordering is the
    whole correctness of this function. Dropping backslashes alone turns
    `\\brtl\\b` into the literal `brtlb`, which no scan will ever produce — so
    the alias compiled into the pattern, matched "rtl" in a résumé, and then
    failed the reverse lookup and was silently dropped. An alias that matches
    and is then discarded is worse than one that never matched: it looks
    present in the lexicon and is absent from every result.

    Zero-width assertions are unnecessary in this lexicon anyway — the
    compiled pattern already brackets the whole alternation with
    `(?<![A-Za-z0-9_])` / `(?![A-Za-z0-9_])` — so this is belt and braces for
    the next person who writes one.
    """
    out: Dict[str, str] = {}
    for alias, canon in alias_to_canon.items():
        literal = alias
        if _looks_like_regex(alias):
            literal = re.sub(r"\\[bBAZ]", "", literal).replace("\\", "")
        out.setdefault(literal, canon)
    return out


_SKILL_RE, _ALIAS_TO_CANON = _compile_lexicon()
_LITERAL_TO_CANON = _alias_lookup(_ALIAS_TO_CANON)


def find_skills(text: str) -> List[str]:
    """Canonical skills mentioned in `text`, first-appearance order."""
    if not text:
        return []
    blob = _norm(text)
    if "distributed or" in blob:
        blob = re.sub(r"\bdistributed or (?:high[- ]scale|scalable|large[- ]scale) ", "distributed ", blob)
    seen: Set[str] = set()
    out: List[str] = []
    for m in _SKILL_RE.finditer(blob):
        canon = _LITERAL_TO_CANON.get(m.group(0))
        if canon and canon not in seen:
            seen.add(canon)
            out.append(canon)
    for canon, (rx, cue) in _SHORT_SKILLS.items():
        if canon in seen:
            continue
        for m in rx.finditer(blob):
            window = blob[max(0, m.start() - _SHORT_WINDOW): m.end() + _SHORT_WINDOW]
            if canon == "cpt coding" and re.search(r"\b(?:f-?1|opt|visa|sponsorship|student)\b", window):
                continue
            if cue.search(window):
                seen.add(canon)
                out.append(canon)
                break
    return out


# ---------------------------------------------------------------------------
# Role families
# ---------------------------------------------------------------------------

#: LEGACY. `tech_taxonomy` (14 families / 101 specialties) is the canonical
#: occupation ontology as of `tech-tax-1.1.0`, and it is what `_score_role`
#: now scores against.
#:
#: This 32-key map is kept for exactly one reason: `job_postings.role_family`
#: is written from it on 405,133 stored rows and three production indexes key
#: on that field (`active_role_cost_posted_at` among them). Deleting it would
#: invalidate the stored value and the indexes in the same commit.
#:
#: So it stays as a BRIDGE, not as a taxonomy: `classify_role` still answers
#: "which legacy family is this" for retrieval and storage, and nothing in the
#: scoring path reads it for role alignment any more. `tech_taxonomy.
#: LEGACY_FAMILY_MAP` translates between the two. When the stored field is
#: re-backfilled onto `tech.role_families`, this can go.
ROLE_FAMILIES: Dict[str, List[str]] = {
    "software_engineering": [
        ".net developer", "net developer", "middleware engineer",
        "software engineer", "software developer", "backend engineer", "back end engineer",
        "frontend engineer", "front end engineer", "full stack", "fullstack",
        "web developer", "application developer", "programmer", "sde",
        "member of technical staff", "mobile engineer", "ios engineer", "ios developer",
        "android engineer", "android developer", "api engineer",
        "software architect", "development engineer",
        # Software-flavored systems roles only. Bare "systems engineer" lives
        # under devops (infra / IT systems) so a Software Engineer chip's
        # family feed is not flooded with generic Systems Engineer postings.
        "software systems engineer",
        # Engineering leadership reads as the same family: the requirements are
        # the discipline's, and a senior IC resume legitimately matches them.
        "engineering manager", "engineering lead", "engineering leader",
        "head of engineering", "director of engineering", "vp of engineering",
        "software development",
        # Customer-facing engineering titles. Deliberately NOT filed under sales:
        # every one of these postings lists an engineering requirement set, which
        # is what the scorer actually measures.
        "solutions architect", "solution architect", "solutions engineer",
        "solution engineer", "forward deployed engineer", "partner engineer",
        # Seniority-prefixed bare engineer. Safe because matching is on literal
        # phrases, so "Staff Civil Engineer" does not contain "staff engineer".
        "staff engineer", "principal engineer", "distinguished engineer",
        "embedded engineer", "firmware engineer", "compiler engineer",
        "graphics engineer", "computer scientist",
        "performance engineer", "integration engineer", "applications engineer",
        "technical lead", "developer advocate", "developer experience",
    ],
    "data_engineering": [
        "data engineer", "analytics engineer", "etl developer", "big data engineer",
        "data platform engineer", "data infrastructure",
    ],
    "data_science": [
        "data scientist", "machine learning engineer", "ml engineer", "ai engineer",
        "research scientist", "applied scientist", "machine learning scientist",
    ],
    "data_analysis": [
        "data analyst", "business analyst", "bi analyst", "business intelligence",
        "reporting analyst", "insights analyst", "operations analyst",
        "strategy analyst", "analytics associate", "insights manager",
        "analytics manager", "decision scientist",
    ],
    "devops": [
        "devops", "dev ops", "site reliability", "sre", "platform engineer",
        "infrastructure engineer", "cloud engineer", "build engineer",
        "release engineer", "systems administrator", "sysadmin",
        # Bare "systems engineer" is infra/IT systems, not software product eng.
        # "software systems engineer" stays in software_engineering.
        "systems engineer",
        "devsecops", "cloud architect", "infrastructure architect", "cloud network engineer",
        "reliability engineer", "tech ops", "cloud operations",
        # The DISCIPLINE form of SRE. Bare "reliability engineering" is a
        # plant discipline and stays in hardware_engineering below, so Levi's
        # "Engineer III, Systems Reliability Engineering" (their SRE team)
        # was filed with the corrosion engineers and left every SRE's board.
        # These start earlier in the title, so the leftmost match wins.
        "site reliability engineering", "systems reliability engineering",
        "software reliability engineering", "service reliability engineering",
        "platform reliability engineering", "infrastructure reliability engineering",
        "production reliability engineering",
    ],
    "security": [
        "security engineer", "security analyst", "information security", "infosec",
        "application security", "appsec", "soc analyst", "penetration tester",
        "cybersecurity", "security architect",
        "detection engineer", "incident response", "security operations",
        "security manager", "security specialist", "threat intelligence",
        "security consultant", "grc analyst", "security engineering",
        # Bare "grc" (governance, risk, compliance) is unambiguous in a title.
        "grc", "security architecture", "vulnerability management",
        "identity and access",
    ],
    "qa": [
        "qa engineer", "quality assurance engineer", "test engineer", "sdet",
        "automation engineer", "qa analyst", "quality engineer",
        # A bare "Senior Tester" is unambiguous in a job title.
        "tester", "quality assurance", "test analyst", "qa specialist", "qa lead",
        "quality control", "test automation",
        # Bare "qa" as a standalone token is only ever quality assurance.
        "qa",
    ],
    "product": [
        "product manager", "product owner", "technical product manager",
        "group product manager",
        "product management", "director of product", "head of product",
        "principal product manager", "product lead", "product strategy",
    ],
    "design": [
        "ux designer", "ui designer", "product designer", "graphic designer",
        "visual designer", "ux researcher", "interaction designer",
        "user researcher", "user research", "design lead", "design manager",
        "motion designer", "content designer", "design system",
    ],
    "it_support": [
        "help desk", "helpdesk", "desktop support", "it support", "technical support",
        "network engineer", "network administrator", "it technician",
        "service desk", "systems analyst", "it analyst", "it operations",
        "field service technician", "it specialist", "systems support",
        "technical specialist", "application support", "sccm", "endpoint",
    ],
    # Never classify a bare "coder", "CDI" (also a French contract) or
    # "auditor" as healthcare. Longer phrases win over the finance noun.
    "medical_coding": [
        "medical coding", "medical coder", "medical records coder", "him coder",
        "certified professional coder", "hospital coder", "pro fee coder",
        "inpatient coder", "outpatient coder", "inpatient coding", "outpatient coding",
        "certified coder", "coder outpatient", "coder inpatient", "clinical documentation quality reviewer",
        "professional fee coder", "facility coder", "hcc coder", "hcc coding",
        "risk adjustment coder", "risk adjustment coding", "risk adjustment analyst",
        "risk adjustment auditor", "hcc auditor", "drg clinical validation",
        "coding audit specialist", "coding compliance specialist", "coding quality specialist",
        "coding auditor", "coding specialist", "coding compliance auditor",
        "coding denials auditor", "drg auditor", "clinical documentation quality & education specialist",
        "coding quality auditor", "coding data quality auditor", "coding quality analyst",
        "drg validator", "drg reviewer", "drg validation", "drg coding",
        "clinical documentation integrity", "clinical documentation improvement",
        "clinical documentation specialist", "cdi specialist",
    ],
    "nursing": [
        "nurse", "registered nurse", " rn ", "lpn", "lvn", "cna",
        "nurse practitioner", "charge nurse", "clinical nurse", "staff nurse",
        "nursing supervisor", "nurse manager",
    ],
    "allied_health": [
        "medical assistant", "radiologic technologist", "pharmacist",
        "pharmacy technician", "harmacy technician", "physical therapist", "occupational therapist",
        "respiratory therapist", "phlebotomist", "medical technologist",
        "surgical technologist", "dental hygienist", "paramedic", "emt",
        "patient care", "caregiver", "care coordinator", "home health aide",
        "medical scribe", "clinical coordinator", "sterile processing",
        "clinical specialist", "sonographer", "veterinary technician", "optician",
    ],
    "physician": [
        "physician", "surgeon", "medical doctor", "hospitalist", "anesthesiologist",
        "psychiatrist", "radiologist",
    ],
    "accounting": [
        "accountant", "accounting", "bookkeeper", "controller", "auditor",
        "accounts payable", "accounts receivable", "tax preparer", "tax associate",
        "staff accountant", "senior accountant", "cpa",
        "payroll", "billing specialist", "financial reporting",
        "revenue accountant", "accounts receivable specialist",
    ],
    "finance": [
        "financial analyst", "finance manager", "investment analyst", "treasury analyst",
        "fp&a", "underwriter", "credit analyst", "loan officer", "actuary",
        # "equity research" sits here so it wins the leftmost match over
        # science_lab's "research associate" in "Equity Research Associate".
        "equity research", "finops", "order to cash", "revenue analyst",
        "pricing analyst", "banker", "treasury", "risk analyst",
        "collections specialist", "billing analyst", "portfolio manager",
        "quantitative analyst",
    ],
    "teaching": [
        "teacher", "instructor", "educator", "professor", "lecturer", "tutor",
        "curriculum specialist", "instructional designer", "teaching assistant",
        "principal of school", "school counselor",
        "curriculum developer", "academic advisor", "instructional coach",
        "training manager", "learning experience", "education specialist",
    ],
    "legal": [
        "paralegal", "legal assistant", "attorney", "lawyer", "counsel",
        "legal secretary", "law clerk", "contract manager", "compliance officer",
        "compliance specialist", "compliance analyst", "immigration specialist",
        "regulatory affairs", "contracts manager", "privacy counsel",
        "compliance manager",
        "vendor compliance", "compliance director", "risk and compliance",
        "ethics and compliance",
        # Bare "compliance" catches the "<domain> Senior Specialist" pattern that
        # qualified phrases miss ("Compliance Senior Specialist").
        "compliance", "communications compliance",
    ],
    "hr": [
        "recruiter", "human resources", "talent acquisition", "hr generalist",
        "hr manager", "people operations", "hr business partner", "hr coordinator",
        "talent management", "people partner", "hris", "compensation analyst",
        "benefits specialist", "employee relations", "learning and development",
        "training specialist", "talent partner",
        "talent development", "workforce", "staffing coordinator",
        # HR systems. "hris" was here and the platform names were not, so a
        # Workday HCM analyst's own titles classified as nothing.
        # Not bare "workday hcm": leftmost-first matching would file "Workday
        # HCM Software Engineer" here.
        "workday analyst", "hcm analyst", "workday consultant",
        "hcm consultant", "hr systems", "people systems",
        # The HRIS market's own titles (2026-10-24 feed check: an HRIS
        # analyst's top 25 was padded with HR managers while "Workday Systems
        # Analyst" filed as it_support and "Workday HCM Specialist" as
        # nothing - retrieval never reached them). Each names an HR platform
        # AND an HR-systems role noun, so "Workday HCM Software Engineer"
        # still reads as software.
        "workday systems analyst", "workday hcm analyst", "workday hcm specialist",
        "workday hcm administrator", "workday hcm consultant", "workday administrator",
        "workday specialist", "workday hris", "hcm specialist", "hcm administrator",
        "successfactors consultant", "successfactors analyst", "successfactors administrator",
        "employee central consultant", "ukg administrator", "ukg analyst", "ukg specialist",
        "oracle hcm analyst", "oracle hcm consultant", "hris specialist", "hris administrator",
    ],
    "marketing": [
        "marketing manager", "marketing specialist", "marketing coordinator",
        "seo specialist", "content marketer", "brand manager", "social media manager",
        "growth marketer", "digital marketing", "content writer", "copywriter",
        "paid media", "field marketing", "product marketing",
        "communications manager", "social media", "demand generation",
        "public relations", "marketing analyst", "events manager",
        "lifecycle marketing", "marketing operations",
        # Qualified forms only: bare "communications" would swallow
        # "Communications Compliance Senior Specialist", which is legal.
        "corporate communications", "internal communications",
        "communications director", "brand marketing", "content strategist",
        "campaign manager",
        # Safe because legal claims "communications compliance" explicitly, and
        # the alternation is ordered longest-first, so the compound wins.
        "communications",
    ],
    "sales": [
        "sales representative", "account executive", "business development",
        "sales manager", "sales development", "inside sales", "sales associate",
        # "account manager" loses to "technical account manager" when both
        # match, because the alternation is ordered longest-first.
        "sales engineer", "sales enablement", "sales operations",
        "solutions consultant", "account manager", "partner development",
        "partnerships manager", "deal desk", "sales specialist",
        "sales consultant", "sales director", "sales lead", "sales support",
        "territory manager", "channel manager", "presales", "pre-sales",
        "revenue operations", "go-to-market", "sales analyst",
        "gtm", "client partnerships", "strategic alliances", "partner manager",
        "renewals", "account director", "commercial lead",
    ],
    "customer_support": [
        "customer support", "customer service", "client success", "customer success",
        "call center", "support specialist", "service advisor",
        "technical account manager", "implementation manager",
        "implementation specialist", "client services", "customer experience",
        "support engineer", "product support", "onboarding specialist",
        "client relationship",
    ],
    "operations": [
        "operations manager", "operations coordinator", "supply chain",
        "logistics coordinator", "warehouse", "inventory specialist",
        "production supervisor", "fulfillment",
        "procurement", "business operations", "operations specialist",
        "operations associate", "operations lead", "operations director",
        "operations analyst", "continuous improvement", "vendor manager",
        "process improvement", "facilities manager", "distribution center",
        "shift supervisor", "plant manager",
        "distribution operations", "property manager", "leasing manager", "inventory control",
        "logistics manager", "warehouse associate", "supply planner",
        "production planner", "materials manager",
    ],
    "project_management": [
        "project manager", "program manager", "scrum master", "delivery manager",
        "project coordinator", "pmo",
    ],
    "admin": [
        "administrative assistant", "office manager", "executive assistant",
        "receptionist", "office coordinator", "administrative coordinator",
        "data entry clerk",
    ],
    "skilled_trades": [
        "electrician", "plumber", "hvac technician", "welder", "machinist",
        "maintenance technician", "millwright", "auto technician", "mechanic",
        "maintenance specialist", "maintenance mechanic", "facilities technician",
        "diesel technician", "hvac", "boilermaker", "pipefitter", "sheet metal",
    ],
    "driving": [
        "truck driver", "delivery driver", "cdl driver", "courier", "chauffeur",
        "driver helper", "route driver", "shuttle driver", "forklift",
    ],
    "construction": [
        "construction manager", "site supervisor", "foreman", "estimator",
        "superintendent", "civil engineer",
        "project engineer", "construction superintendent", "field superintendent",
        "surveyor", "architectural designer",
    ],
    "hospitality": [
        "chef", "line cook", "sous chef", "server", "bartender", "housekeeper",
        "hotel manager", "front desk agent", "banquet",
        "restaurant manager", "food service", "barista", "dishwasher",
        "kitchen manager", "catering", "grill cook", "grille cook", "prep cook",
    ],
    "retail": [
        "retail associate", "cashier", "store manager", "merchandiser",
        "sales floor", "shift lead",
        "keyholder", "key holder", "retail sales", "store associate",
        "sales floor associate", "visual merchandiser", "stocker",
        "grocery clerk", "dairy clerk", "bakery clerk", "frozen clerk", "produce clerk",
        "meat clerk", "deli clerk", "delicatessen clerk", "courtesy clerk", "floral clerk",
        "floral designer", "stock assistant manager", "pay station clerk", "fresh clerk",
    ],
    "social_work": [
        "social worker", "case manager", "counselor", "therapist", "clinician",
        "behavioral health", "community outreach",
        "care manager", "youth counselor", "substance abuse", "peer support",
    ],
    # Physical / industrial engineering. Previously homeless: every one of these
    # fell to "other" and was therefore unreachable by role-family retrieval,
    # while the nearest existing families would have been actively wrong
    # (a Mechanical Engineer is not construction, and not software).
    "hardware_engineering": [
        "supplier development engineer", "supplier quality engineer",
        "mechanical engineer", "electrical engineer", "manufacturing engineer",
        "process engineer", "industrial engineer", "design engineer",
        "hardware engineer", "controls engineer", "structural engineer",
        "chemical engineer", "aerospace engineer", "rf engineer",
        "validation engineer", "packaging engineer", "fire safety engineer",
        "facade engineer", "electronics engineer", "product engineer",
        "tooling engineer", "materials engineer", "reliability engineering",
        # Power and utility engineering. None of these named a family, so a
        # power-systems graduate's resume classified as nothing and the feed
        # retrieved the whole market for them; stored postings fell through to
        # their body and read `legal` ("Power Systems Studies Engineer II") or
        # `operations` ("Senior Electrical Power Engineer").
        "electrical power", "power systems engineer", "power system engineer",
        "power engineer", "power systems studies", "substation engineer",
        "protection engineer", "protection and control engineer",
        "relay engineer", "electrical design", "electrical designer",
    ],
    "science_lab": [
        "lab technician", "laboratory technician", "research associate", "chemist",
        "biologist", "microbiologist", "scientist i", "lab assistant",
        "research technician", "formulation scientist", "process scientist",
        "principal scientist", "senior scientist", "staff scientist",
        "preclinical", "clinical development", "bioinformatics",
        "assay development",
    ],
}

# Adjacent families get partial role credit; a career change inside a
# neighbourhood is a real, defensible fit signal, a jump across it is not.
RELATED_FAMILIES: Dict[str, Set[str]] = {
    "software_engineering": {"data_engineering", "devops", "qa", "security",
                             "data_science", "hardware_engineering"},
    "data_engineering": {"software_engineering", "data_science", "data_analysis", "devops"},
    "data_science": {"data_engineering", "data_analysis", "software_engineering"},
    "data_analysis": {"data_science", "data_engineering", "finance", "operations"},
    "devops": {"software_engineering", "it_support", "security", "data_engineering"},
    "security": {"software_engineering", "devops", "it_support"},
    "qa": {"software_engineering", "data_analysis"},
    "product": {"project_management", "data_analysis", "design", "marketing"},
    "design": {"product", "marketing"},
    "it_support": {"devops", "security", "customer_support"},
    "nursing": {"allied_health", "physician", "social_work"},
    "allied_health": {"nursing", "physician", "science_lab"},
    "physician": {"nursing", "allied_health"},
    "accounting": {"finance", "data_analysis", "admin"},
    "finance": {"accounting", "data_analysis"},
    "teaching": {"social_work", "admin"},
    "legal": {"admin", "hr"},
    "hr": {"admin", "legal", "operations"},
    "marketing": {"sales", "design", "product"},
    "sales": {"marketing", "customer_support", "retail"},
    "customer_support": {"sales", "retail", "admin", "it_support"},
    "operations": {"project_management", "supply_chain", "admin", "retail"},
    "project_management": {"product", "operations", "construction"},
    "admin": {"customer_support", "hr", "operations"},
    "skilled_trades": {"construction", "operations"},
    "driving": {"operations"},
    "construction": {"skilled_trades", "project_management"},
    "hospitality": {"retail", "customer_support"},
    "retail": {"customer_support", "sales", "hospitality"},
    "social_work": {"nursing", "teaching"},
    "science_lab": {"allied_health", "data_science"},
    # `hardware_engineering` is a family `classify_role` and
    # `effective_role_family` can both RETURN, but it had no entry here - so
    # `RELATED_FAMILIES.get("hardware_engineering")` was always empty, the
    # legacy tier was always `unrelated`, and `_eligibility` turned that into
    # a hard INELIGIBLE with the score capped at 34. It is the only producible
    # family in `ROLE_FAMILIES` that was missing, and 150 of 7,054 live
    # software-titled postings (2.1%) route to it - "AWS Cloud Engineering
    # Intern", "Site Reliability Engineer (Manufacturing Infrastructure)".
    # Embedded and firmware work is adjacent to software, not a different
    # field; the edge is declared in both directions, as every other pair here
    # is.
    "hardware_engineering": {"software_engineering", "devops", "qa"},
}


def _compile_families() -> Tuple[re.Pattern, Dict[str, str]]:
    phrase_to_family: Dict[str, str] = {}
    for fam, phrases in ROLE_FAMILIES.items():
        for p in phrases:
            phrase_to_family.setdefault(p.strip(), fam)
            # `classify_role` folds in-word hyphens, so "pre-sales" must also
            # be findable as "pre sales".
            folded = re.sub(r"(?<=[a-z0-9])-\s?(?=[a-z])", " ", p.strip())
            phrase_to_family.setdefault(folded, fam)
    ordered = sorted(phrase_to_family, key=len, reverse=True)
    body = "|".join(re.escape(p) for p in ordered)
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + body + r")(?![A-Za-z0-9_])"), phrase_to_family


_FAMILY_RE, _PHRASE_TO_FAMILY = _compile_families()

# The generic finance noun wins a left-to-right search on reversed job titles.
# Match only the role at the start and its immediate clinical qualification.
# Inventory normalization replaces commas and colons with spaces.
CLINICAL_AUDITOR = re.compile(
    r"^(?:(?:sr\.?|senior|lead)\s+)?auditor[\s–—,:/-]+"
    r"(?:medical[ -]coding|coding[ -]compliance|drg[ -](?:clinical[ -])?validation|risk[ -]adjustment)\b")

# The software families. A title that resolves into one of these but carries a
# PHYSICAL-engineering qualifier has been misread.
_SOFTWARE_FAMILIES = frozenset({
    "software_engineering", "devops", "data_engineering", "data_science",
    "data_analysis", "security", "qa", "it_support",
})

# Physical / plant / hardware domain qualifiers. Measured problem: the taxonomy
# matches the ROLE NOUN ("reliability engineer" -> devops, "systems engineer" ->
# devops) and ignores the qualifier in front of it, so a live
# US-only devops feed ranked these ABOVE real SRE roles for a cloud engineer:
#
#   "Corrosion Reliability Engineer II/III"            -> devops   (score 75)
#   "Staff Hardware Reliability Engineer"              -> devops
#   "Build Reliability Engineer II, Propulsion"        -> devops
#   "Senior Reliability Engineer - Power Electronics"  -> devops
#   "Instrument and Electrical Reliability Engineer"   -> devops
#   "Power Systems Engineer III - Generator/Plant ..." -> software_engineering
#
# 30 of the 565 postings in the devops family were mechanical/hardware roles
# of this shape. They are real engineering jobs — they belong in
# `hardware_engineering`, which the taxonomy already has (Mechanical, Chemical
# and Process Engineer all classify there correctly) — just not in a software
# candidate's feed. Word-boundary matched, and deliberately NOT including
# "systems"/"platform"/"build" on their own, which are ordinary software words.
_PHYSICAL_QUALIFIER_RE = re.compile(
    r"(?<![a-z])("
    r"corrosion|propulsion|geotechnical|metallurg\w*|welding|hvac|"
    r"mechanical|structural|civil|chemical|petroleum|pipeline|drilling|"
    r"refinery|plant|generator|turbine|boiler|instrumentation|instrument and|"
    r"power electronics|power systems|power generation|power distribution|"
    r"electrical grid|substation|electrical|electromechanical|hardware|firmware|"
    r"rf |antenna|semiconductor|wafer|fab |foundry|"
    r"manufacturing|industrial|process safety|machining|tooling|"
    r"aerospace structures|airframe|avionics hardware|automotive body|"
    r"packaging|textile|agricultural|marine|mining|nuclear|"
    r"wastewater|water treatment|environmental|hydraulic|pneumatic|"
    r"facilities|maintenance|hvacr|calibration"
    r")(?![a-z])", re.IGNORECASE)


#: A role an employer could only mean as software, whatever team it sits on.
_UNAMBIGUOUS_SOFTWARE_HEAD = re.compile(
    r"(?<![a-z])(software|developer|data engineer|data scientist|data analyst|"
    r"application development|"
    r"front ?end|back ?end|full ?stack|web|mobile|ios|android|devops|cloud)(?![a-z])")
_TITLE_SEGMENT_SPLIT = re.compile(r"\s*(?:,|\s-\s|\s–\s|\s—\s|\(|\||/|:)\s*")


_SOFTWARE_MAINTENANCE = re.compile(
    r"(?<![a-z])(application|software|systems?)\s+(development\s+and\s+)?"
    r"(maintenance|support)(?![a-z])")


#: Role phrases no plant uses, so a physical word beside them is the team
#: ("Tooling & Automation Site Reliability Engineering (SRE)"), never the job.
_NEVER_PHYSICAL_PHRASES = frozenset({
    "site reliability", "site reliability engineering", "sre", "devops", "devsecops",
})


def _names_a_physical_domain(blob: str) -> bool:
    """`_PHYSICAL_QUALIFIER_RE`, except that "Application Development and
    Maintenance" is software being maintained, not a plant."""
    return bool(_PHYSICAL_QUALIFIER_RE.search(_SOFTWARE_MAINTENANCE.sub(" ", blob)))


def _team_name_only_qualifier(blob: str) -> bool:
    """True when the physical word is the TEAM, not the job.

    "Software Engineer, Test Frameworks & Tooling" and "Data Engineer,
    Hardware & Consumer Devices" are software roles named for the group they
    serve; both read `hardware_engineering` and left every software feed
    (live, 2026-10-06). The veto still stands when the qualifier modifies the
    role itself ("Hardware Reliability Engineer") or when the role noun is one
    a plant also uses ("Reliability Engineer - Power Electronics").
    """
    head = _TITLE_SEGMENT_SPLIT.split(blob, maxsplit=1)[0]
    return bool(_UNAMBIGUOUS_SOFTWARE_HEAD.search(head)) \
        and not _PHYSICAL_QUALIFIER_RE.search(head)


_EARLY_ROLE_NOUN = (r"(intern|interns|internship|co ?op|apprentice\w*|trainee|"
                    r"new ?grad\w*|graduate|resident|residency|fellow|fellowship|"
                    r"engineer|scientist|researcher|analyst|developer|specialist)")
#: Discipline-noun titles, tried only when no role phrase matched.
_DISCIPLINE_FAMILIES: Sequence[Tuple[str, re.Pattern]] = (
    ("software_engineering", re.compile(
        r"(?<![a-z])(software|web|back ?end|front ?end|full ?stack|mobile|ios|"
        r"android|platform|cloud|api|application|systems software)\s+"
        r"(engineering|development)(?![a-z])")),
    ("data_engineering", re.compile(r"(?<![a-z])data\s+engineering(?![a-z])")),
    # NOT bare "infrastructure" or "production" engineering: a water utility
    # and an assembly line use both ("Water Infrastructure Engineering
    # Intern", "Production Engineering (Assembly)").
    ("devops", re.compile(
        r"(?<![a-z])(devops|site reliability|cloud infrastructure|"
        r"platform infrastructure)\s+engineering(?![a-z])")),
    ("security", re.compile(
        r"(?<![a-z])(security|cybersecurity|cyber security)\s+engineering(?![a-z])")),
    # NOT bare "quality" or "test" engineering: on a factory floor those are
    # manufacturing roles ("Material Quality Engineering Co-Op", "Quality
    # Engineering Technician, Dimensional"), and `qa` here means software QA.
    ("qa", re.compile(
        r"(?<![a-z])(software quality|quality assurance|software test|"
        r"test automation)\s+engineering(?![a-z])")),
    ("data_science", re.compile(
        r"(?<![a-z])(machine learning|deep learning|data science|applied science|"
        r"artificial intelligence|computer vision|natural language processing)"
        r"(?![a-z]).{0,40}?(?<![a-z])" + _EARLY_ROLE_NOUN + r"(?![a-z])|"
        r"(?<![a-z])" + _EARLY_ROLE_NOUN + r"(?![a-z]).{0,24}?(?<![a-z])"
        r"(machine learning|data science|applied science)(?![a-z])")),
    # Also the DEGREE form, which is how `build_resume_profile` reads a resume
    # whose titles name no discipline: "B.E. in Electrical and Electronics
    # Engineering", "MS Power Systems Engineering". NOT bare "electronics and
    # communication": in India that degree feeds software and data far more
    # often than hardware, so it decides nothing on its own.
    ("hardware_engineering", re.compile(
        r"(?<![a-z])(hardware|electrical|mechanical|firmware|embedded|"
        r"electronics|chemical|aerospace|industrial|manufacturing|materials|"
        r"power|power systems?|electrical (and|&) electronics?)\s+"
        r"engineering(?![a-z])")),
)


_IT_SERVER = re.compile(
    r"(?<![a-z])(sql|windows|linux|unix|web|application|app|database|db|exchange|"
    r"sharepoint|mail|file|proxy|virtual|vmware|cloud|game|media|build|"
    r"mcp|api)\s+servers?(?![a-z])"
    r"|(?<![a-z])servers?[\s\-]+(side|admin|administrator|administration|"
    r"engineer|engineering|developer|architect|infrastructure|support|"
    r"technician|operations|hardware|platform|systems?)(?![a-z])")
_IT_SERVER_WORD = re.compile(r"(?<![a-z])servers?(?![a-z])")
#: Database administration and development: the data family, by title.
_DATABASE_ROLE = re.compile(
    r"(?<![a-z])(dba|database\s+(administrator|admin|engineer|developer|"
    r"architect|specialist)|sql\s+server\s+(developer|dba|administrator|"
    r"engineer)|sql\s+developer)(?![a-z])")


_INTRAWORD_HYPHEN = re.compile(r"(?<=[a-z0-9])-\s?(?=[a-z])")


# Use the same bounded job titles for discovery and classification. Older
# postings may still carry an unrelated family from the description.
SPECIALIST_TITLES = {
    "data_science": re.compile(
        r"\b(?:(?:ai|ml|machine learning)[ -]+(?:agentic|agents?|frameworks?|platform)|"
        r"agentic[ -]+ai|deep[ -]+learning(?: (?:and|&) image processing)?)"
        r"[ -]+(?:engineer|developer)\b"),
    "devops": re.compile(r"\bobservability[ -]+engineer\b"),
    "software_engineering": re.compile(
        r"\b(?:workday|salesforce|servicenow|mulesoft|api|enterprise|applications?)"
        r"[ -]+integrations?[ -]+developer\b"),
}


INTEGRATION_ARCHITECT = re.compile(
    r"\b(?:data(?:\s*(?:and|&|/)\s*|\s+)|api\s+|enterprise\s+|applications?\s+)"
    r"integration architect\b")


def engineering_specialty(title: str, body: str = "") -> Optional[str]:
    """Disambiguate a role before a team name or generic role noun wins."""
    if re.search(r"\bit applications? architect\b", title):
        return "architecture"
    if "integration architect" in title and not _names_a_physical_domain(title):
        if INTEGRATION_ARCHITECT.search(title) or re.search(
                r"\b(?:middleware|microservices|mulesoft|ipaas|api gateway|restful apis?)\b", body):
            return "architecture"
    if (re.fullmatch(r"(?:(?:senior|sr\.?|junior|jr\.?|lead) )?developer(?: [1-5iv]+)?", title.strip())
            and re.search(r"\bmicroservices|backend software|software development|software engineer", body)):
        return "general_software"
    if "engineer" not in title or _UNAMBIGUOUS_SOFTWARE_HEAD.search(title):
        return None
    if re.search(r"\bdistribution (?:planning )?engineer\b", title) and re.search(
            r"\b(?:distributed energy resources?|electric vehicle infrastructure|"
            r"electric distribution|power flow|electric grid)\b", body):
        return "physical_engineering"
    if body and INDUSTRIAL_CANDIDATE.fullmatch(title.strip()):
        if (re.search(r"\b(?:avionics|fracas|mil-std-\d+|machining|cnc|electromechanical)\b", body)
                and re.search(r"\b(?:failure analysis|failure reporting|cad|reliability testing|"
                              r"manufacturing processes|environmental testing)\b", body)):
            return "physical_engineering"
    if re.search(r"\banalog (?:ic )?design engineering\b", title):
        return "analog_mixed_signal"
    if re.search(r"\b(power applications engineer|applications engineer\W+power)\b", title):
        return "hardware_engineering"
    if re.search(r"\b(cleanliness (?:&|and) contamination control|engineer\W+utility)\b", title):
        return "physical_engineering"
    if "customer engineer" in title and "field service engineer" in body and "equipment" in body:
        return "physical_engineering"
    if "performance engineer" in title and re.search(r"photovoltaic plants|grid-scale battery storage", body):
        return "physical_engineering"
    if re.search(r"\bapplications? engineer\b", title) and "semiconductor" in body and re.search(
            r"analog circuits?|device electrical fail|lidar|power system design|rf cascade", body):
        return "hardware_engineering"
    return None


INDUSTRIAL_CANDIDATE = re.compile(
    r"(?:(?:senior|sr\.?|junior|jr\.?|lead|principal|staff) )?"
    r"(?:reliability|design (?:and|&) prototyping) engineer(?: [1-5iv]+)?")


def _specialty_family(specialty: str) -> str:
    return ("software_engineering" if specialty in {"architecture", "general_software"}
            else "hardware_engineering")


# HR platform roles often put a module or a seniority marker between the
# product and occupation. Reuse this bounded vocabulary for legacy inventory.
HR_PLATFORM = (r"\b(?:workday|hcm|hris|hrms|hr systems?|people systems|hr technology|"
               r"human resources? information systems?|successfactors|dayforce|ukg|peoplesoft)\b")
_HR_PLATFORM_ROLE = re.compile(
    # PeopleSoft alone also serves finance and campus administration.
    r"(?!\bpeoplesoft\b(?![ -]+(?:hcm|hr|payroll)\b))" +
    HR_PLATFORM + r"(?:[\s,./&()-]+(?:business|systems?|cloud|core|hr|hcm|ukg|implementation|"
    r"configuration|compensation|benefits|time|payroll|functional|technical|talent|management|"
    r"reporting|lead|sr|senior|integrations?)){0,5}[\s,./&()-]+"
    r"(?:analyst|administrator|consultant|specialist)\b"
    r"|\b(?:solutions? manager|analyst|specialist|lead)[, -]+(?:hr technology|people systems|hris)\b")


_POWER_ROLE = re.compile(
    r"\b(?:(?:electric(?:al)?|dc) distribution|transmission line|grid resilience|"
    r"power (?:station|generation)|i\s*&\s*c|instrumentation (?:and |& )?controls?)"
    r"(?: (?:design|hardware|fossil|reliability|systems?)){0,3} engineer(?:ing)?\b")


def _power_engineering_title(blob: str) -> bool:
    return bool(_POWER_ROLE.search(blob) and not re.search(
        r"\b(?:software|civil|mechanical|structural|sales|network|security|cloud|data) engineer", blob))


def classify_role(text: Any) -> Optional[str]:
    """Role family for a title (or a short blob). Returns None when nothing
    matches. It NEVER falls back to software_engineering: defaulting an
    unrecognised nontechnical title into an engineering family is exactly the
    failure this engine exists to prevent."""
    # "Front-End", "Back-End", "Full-Stack": the phrase table spells these
    # "front end" / "frontend", and a hyphen is neither, so "Full-Stack
    # Developer" and "Back-End Engineer" classified as nothing and were stored
    # under whatever the body suggested - `other`, `teaching`, `retail` (~80
    # active postings, 2026-11-02), never reaching a software user's board.
    # Only a hyphen INSIDE a word is folded; " - " still separates a role from
    # its team (`_TITLE_SEGMENT_SPLIT`).
    blob = _INTRAWORD_HYPHEN.sub(" ", _norm(text))
    if not blob.strip():
        return None
    if len(blob) <= 180 and _HR_PLATFORM_ROLE.search(blob):
        return "hr"
    if len(blob) <= 180 and "auditor" in blob and CLINICAL_AUDITOR.match(blob):
        return "medical_coding"
    if len(blob) <= 180 and _power_engineering_title(blob):
        return "hardware_engineering"
    if re.fullmatch(r"(?:(?:senior|sr\.?|assistant) )?manager[,\s-]+corporate finance", blob.strip()):
        return "finance"
    if "coder" in blob:
        blob = re.sub(r"\bcoder\s*[-,:/]\s*(inpatient|outpatient)\b", r"coder \1", blob)
    specialty = engineering_specialty(blob)
    if specialty:
        return _specialty_family(specialty)
    if "engineer" in blob or "developer" in blob:
        for family, pattern in SPECIALIST_TITLES.items():
            if pattern.search(blob) and not _names_a_physical_domain(blob):
                return family
    # A machine, not a waiter. "server" is a hospitality title, and every
    # "SQL Server Developer", "Windows Server Administrator" and "Linux Server
    # Engineer" was being filed with the bartenders - hidden from the people
    # it is for and shown to the people it is not.
    if _IT_SERVER.search(blob):
        if _DATABASE_ROLE.search(blob):
            return "data_engineering"
        blob = _IT_SERVER_WORD.sub(" ", blob)
    elif _DATABASE_ROLE.search(blob) and not _FAMILY_RE.search(blob):
        return "data_engineering"
    m = _FAMILY_RE.search(blob)
    if m:
        fam = _PHRASE_TO_FAMILY.get(m.group(0))
        if (fam == "medical_coding" and len(blob) <= 180 and
                re.search(r"\bsoftware (?:development|developer|engineer(?:ing)?)\b", blob)):
            return "software_engineering"
        # A physical-domain qualifier vetoes a software reading. "Hardware
        # Reliability Engineer" is a hardware role that happens to contain the
        # phrase "reliability engineer"; reading it as SRE puts a corrosion
        # engineer at the top of a cloud engineer's feed.
        if fam in _SOFTWARE_FAMILIES and _names_a_physical_domain(blob) \
                and not _team_name_only_qualifier(blob) \
                and m.group(0) not in _NEVER_PHYSICAL_PHRASES:
            return "hardware_engineering"
        return fam
    # The DISCIPLINE form: "Software Engineering Intern", "Data Science
    # Intern", "Machine Learning Intern". The phrase table knows the role noun
    # ("software engineer") and not the discipline, so every internship titled
    # this way had no family. Reached only when no phrase matched at all.
    for fam, rx in _DISCIPLINE_FAMILIES:
        if rx.search(blob):
            if fam in _SOFTWARE_FAMILIES and _names_a_physical_domain(blob) \
                    and not _team_name_only_qualifier(blob):
                return "hardware_engineering"
            return fam
    # "nurse"/"rn" appear as bare tokens far more than as phrases.
    if re.search(r"(?<![A-Za-z0-9_])(nurse|nursing|rn)(?![A-Za-z0-9_])", blob):
        return "nursing"
    if re.search(r"(?<![A-Za-z0-9_])(teacher|teaching)(?![A-Za-z0-9_])", blob):
        return "teaching"
    if re.search(r"(?<![A-Za-z0-9_])(developer|engineer)(?![A-Za-z0-9_])", blob) and \
            re.search(r"(software|web|backend|back end|frontend|front end|application|"
                      r"platform|api|mobile|cloud)", blob):
        return "software_engineering"
    return None


# ---------------------------------------------------------------------------
# Seniority
# ---------------------------------------------------------------------------

# The bands, lowest to highest. `intern` is a band of its own and NOT a synonym
# for `entry`: a candidate six weeks from a Master's is looking for a new-grad
# role, and folding internships into `entry` fills that feed with unpaid summer
# positions while burying the graduate programmes they actually want. The
# separation also runs the other way - an intern posting is a real result for
# someone still enrolled.
#: `principal` is its own band, between `staff` and `director`.
#:
#: It used to fold into `director`, and that was wrong in both directions.
#: A Principal Engineer is a senior INDIVIDUAL CONTRIBUTOR, not a people
#: manager, so folding them together made a "Principal Engineer" search
#: return engineering directors and vice versa. It was also unreachable:
#: `tech_feed_service.normalize_request` accepts `principal` as a seniority
#: filter and `tech_taxonomy._SENIORITY_ORDER` has always carried it, so a
#: user could select a band that `job_postings.seniority` could never hold —
#: the same shape of silent-zero-results bug `_LEVEL_ALIASES` documents.
#: These three vocabularies now agree.
LEVELS: Tuple[str, ...] = ("intern", "entry", "mid", "senior", "staff",
                           "principal", "director", "executive")

# Titles that contain a band word but do NOT carry that band. Checked BEFORE
# `_LEVEL_PATTERNS`, because each one is a measured misclassification off the
# live inventory (2026-08-27, 284,416 postings):
#
#   "staff"     -> 59,218 rows, 21% of the corpus, which is not a shape any
#                  real labour market has. The bulk were "RN Staff Nurse",
#                  "Staff Accountant" and "Staff Pharmacist", where "staff"
#                  means rank-and-file - the OPPOSITE of the IC staff band.
#   "manager"   -> "Restaurant Shift Manager", "Retail Store Manager",
#                  "PT Merchandising Manager" all read as staff-level ICs.
#   "assistant" -> pulled "Assistant Director" and "Assistant Vice President"
#                  down into entry.
#   "associate" -> pulled "Associate Director" and "Associate Professor" down
#                  into entry.
_STAFF_IS_RANK_AND_FILE = re.compile(
    r"(?<![a-z])staff\s+(nurse|rn|lpn|cna|pharmacist|physician|therapist|"
    r"technician|tech|technologist|assistant|associate|accountant|auditor|"
    r"attorney|counsel|writer|editor|chaplain|counselor|aide|clerk|"
    r"interpreter|dietitian|psychologist|surveyor|appraiser|sergeant|officer)"
    r"(?![a-z])")
# "Member of Technical Staff" / "MTS" is a job-family label, not the IC staff
# band: on the live corpus it reads `staff` off the bare word and hides the
# role from new-grad/entry users and the guest entry view, even when the title
# literally says "New Grad". With the staff rung skipped, the scan falls
# through to the entry rung when an early-career word is present, else returns
# None (unknown) — "unknown is not a no".
_STAFF_IS_MTS = re.compile(
    r"(?<![a-z])member\s+of\s+(?:[a-z]+\s+)?technical\s+staff(?![a-z])|"
    r"(?<![a-z])MTS(?![a-z])|"
    r"(?<=member of )technical\s+staff(?![a-z])", re.IGNORECASE)
# "Assistant/Associate <senior thing>" is senior, not junior.
_JUNIOR_WORD_IS_SENIOR = re.compile(
    r"(?<![a-z])(assistant|associate|deputy)\s+"
    r"(director|vice president|vp|president|dean|professor|principal|chief|"
    r"head|superintendent|controller|treasurer|commissioner|administrator|"
    r"general counsel|partner)(?![a-z])")

# The reverse demotion: band words that mean TRAINEE in medicine and academia.
# "Clinical Fellow", "Research Fellow" and "Chief Resident" are early-career
# posts, and reading them as director/executive puts a first-year doctor in the
# same band as a VP.
_SENIOR_WORD_IS_TRAINEE = re.compile(
    r"(?<![a-z])((clinical|research|post ?doctoral|postdoc|teaching|medical|"
    r"surgical|academic|graduate)\s+fellow|chief\s+resident|"
    r"fellowship)(?![a-z])")

#: An engineering manager, in every spelling live titles use: "Software
#: Engineering Manager", "Engineering Manager II", "Site Reliability Engineering
#: (SRE) Manager", "Manager, Software Engineering", "Manager, Technology
#: Delivery". "Business Development Manager" is a sales role and is excluded.
_ENGINEERING_MANAGER = (
    r"(?<![a-z])(?<!business )(?:software|engineering|development|devops|sre|"
    r"platform|infrastructure|reliability)\s+(?:\([a-z/&]+\)\s+)?manager(?![a-z])|"
    r"(?<![a-z])manager,?\s+(?:of\s+)?(?:software|engineering|platform|"
    r"infrastructure|technology)(?![a-z])")

_LEVEL_PATTERNS: Sequence[Tuple[str, re.Pattern]] = (
    # 1. Internships and co-ops FIRST, so "Software Engineer Intern" does not
    #    fall through to the entry rule and become indistinguishable from a
    #    new-grad role.
    ("intern", re.compile(r"(?<![a-z])(intern|interns|interne|internship|"
                          r"co[ -]?op|summer analyst|summer associate|"
                          r"industrial placement|work placement|"
                          r"placement student|student worker|"
                          r"student assistant|praktikum)(?![a-z])")),
    # `avp` is deliberately absent: at a bank "AVP" is Assistant Vice
    # President, a mid-band individual contributor, not an officer.
    ("executive", re.compile(r"(?<![a-z])(chief|c[eft]o|coo|cio|ciso|cmo|chro|"
                             r"vp|svp|evp|vice president|head of|"
                             r"president|managing director|"
                             r"executive director)(?![a-z])")),
    # `partner` is deliberately absent: "Partner Solutions Engineer" and
    # "Channel Partner Manager" are not partners.
    # `principal`, `distinguished` and `fellow` are the IC ladder above
    # staff; `director` and friends are the management ladder. Reading them
    # as one band meant a Principal Engineer and an Engineering Director were
    # the same result.
    ("director", re.compile(r"(?<![a-z])(director|dean|superintendent)(?![a-z])")),
    ("principal", re.compile(r"(?<![a-z])(principal|distinguished|"
                             r"fellow|senior\s+principal)(?![a-z])")),
    # 4. The IC staff band. `manager`, `supervisor` and `lead` are NOT here any
    #    more - see `_MANAGER_LEVEL` below, which reads them at the band they
    #    actually sit at.
    ("staff", re.compile(r"(?<![a-z])(staff|architect)(?![a-z])")),
    # The numeric alternatives carry their own, TIGHTER boundaries: a bare
    # `(?<![a-z])` lets the trailing digit of "Engineer R-1234" match `[34]`
    # and file the posting as senior, and the trailing `.` of "Autonomy 2.0"
    # gets past a plain `(?![a-z0-9])`.
    # "Lead <...> Engineer/Developer/Scientist" is a senior IC title (live:
    # JPMorgan's "Lead Software Engineer" asks 5+ years and read `mid`); a bare
    # "Lead" or "Team Lead" stays with the manager rules below ("Lead Cashier").
    # Rungs V/VI and 5/6 are senior too (Netflix "Software Engineer 5").
    ("senior", re.compile(r"(?<![a-z])(senior|snr|sr\.?)(?![a-z])|"
                          # People who manage or lead ENGINEERS, read here so a
                          # rung cannot outrank them: "Engineering Manager II",
                          # "Test Engineering Manager 2" and "Site Reliability
                          # Engineering (SRE) Manager" all read `mid` and showed
                          # on Entry+Mid boards (live, 2026-10-03).
                          + _ENGINEERING_MANAGER + r"|"
                          r"(?<![a-z])(?:engineering|software|development|devops|"
                          r"sre|platform|infrastructure)\s+(?:team|pod|squad)\s+lead(?![a-z])|"
                          r"(?<![a-z])(?:engineer|developer)\s*,\s*lead(?![a-z])|"
                          r"(?<![a-z])lead\s+(?:[a-z/+#.-]+\s+){0,2}"
                          r"(?:engineer|developer|scientist|programmer|administrator)(?![a-z])|"
                          # ...and the lead AFTER the discipline: "Site Reliability
                          # Engineering Lead", "Tech Lead". "Team Lead" and
                          # "Shift Lead" stay with the manager rules.
                          r"(?<![a-z])(?:engineering|engineer|software|reliability|"
                          r"platform|infrastructure|devops|sre|ml|qa|security|"
                          r"frontend|backend|data\s+engineering)\s+lead(?![a-z])|"
                          r"(?<![a-z])tech(?:nical)?\s+lead(?![a-z])|"
                          r"(?<![a-z0-9])(i{3,4}|iv|vi?|[3-6])(?![a-z0-9.])")),
    # 6. Early career. This list is the answer to "I never see early-career
    #    roles": the old one carried only intern/junior/graduate/trainee/
    #    apprentice/associate/assistant, and so missed the phrasing most large
    #    employers actually use for their graduate pipeline - "New Grad",
    #    "Early Career", "Campus Hire", "Rotational Program", "University
    #    Graduate", "Engineer I". Every alternative below appears in live
    #    inventory titles.
    ("entry", re.compile(
        r"(?<![a-z])("
        r"new\s?grad(uate)?s?|recent\s+grad(uate)?|university\s+grad(uate)?|"
        # A class year next to "grad" is a graduate intake: "Software Engineer
        # Grad 2027" (Pure Storage) named no level and was cut from every
        # entry-level board.
        r"grad(uate)?s?\s+20\d\d|20\d\d\s+grad(uate)?s?|"
        r"college\s+grad(uate)?|grad(uate)?\s+(engineer|developer|analyst|"
        r"scientist|programme|program|scheme|role|hire|trainee)|"
        r"campus\s+(hire|recruit|program|programme)|on[ -]campus|"
        # A bare "(Campus)" is a graduate-hire marker, but only on an
        # ENGINEERING title: scope it to a tech role noun within a short
        # bounded distance, in either order, so "Software Engineer (Campus)"
        # reads entry while "Campus Police"/"Campus Security" do not.
        r"campus(?:[^a-z0-9]+(?:[a-z]+\s+){0,2}(engineer|developer|programmer|"
        r"software|data\s+scientist|analyst|sde|swe))|"
        r"(engineer|developer|programmer|software|data\s+scientist|analyst|"
        r"sde|swe)(?:[^a-z0-9]+(?:[a-z]+\s+){0,2}campus)|"
        r"early\s+(career|professional|talent)|early[ -]in[ -]career|"
        r"entry[ -]?level|entry\s+career|"
        r"rotational|rotation\s+program|"
        r"leadership\s+development\s+program|"
        r"junior|jnr|jr\.?|trainee|apprentice(ship)?|fresher|"
        r"graduate|associate|assistant|"
        r"level\s*1|l1|tier\s*1|grade\s*1"
        r")(?![a-z0-9])|"
        r"(?<![a-z0-9])(i|1)(?![a-z0-9.])")),
    # 7. Rung two of a numbered ladder. It used to share the entry rule, so
    #    "Software Engineer II", "Program Manager 2" and "Private Client
    #    Advisor II" all read entry - on live inventory they asked for 3, 6-8
    #    and 12+ years. On every ladder that numbers its rungs, I is the
    #    entry rung and II is the next one up. Checked AFTER the entry words,
    #    so "Junior Engineer II" still reads junior.
    ("mid", re.compile(
        r"(?<![a-z])(level\s*2|l2|tier\s*2|grade\s*2)(?![a-z0-9])|"
        r"(?<![a-z0-9])(ii|2)(?![a-z0-9.])|"
        # 8. The band said in words: "Mid-Level Test & Evaluation Engineer"
        #    read no level at all (live, 2026-11-05), and "Intermediate
        #    Developer" is how Canadian boards title the same rung.
        #    "Early-Mid Level" / "Entry-Mid" span two bands: leave them to the
        #    stated years, or an entry-level filter would lose them.
        r"(?<![a-z])(?<!early[- ])(?<!entry[- ])(mid[ -]?level|mid[ -]?career|intermediate(?!\s+care))(?![a-z])")),
)

# Management titles, read by what they MANAGE rather than by the bare word.
# Checked after the executive/director rules (so "Director of Engineering" and
# "VP, Sales" are already claimed) and before the IC bands.
_MANAGER_LEVEL: Sequence[Tuple[str, re.Pattern]] = (
    # A senior/group/general manager is a real second-line band.
    # An ENGINEERING manager leads engineers - live, NVIDIA's "Software
    # Engineering Manager" asks 8+ years with 3+ leading teams - and fell to
    # the generic `mid` rule meant for "Restaurant Manager".
    ("senior", re.compile(r"(?<![a-z])(senior|sr\.?|group|general|regional|"
                          r"district|division|area|plant|site|national|global)"
                          r"\s+manager(?![a-z])|" + _ENGINEERING_MANAGER)),
    # An assistant/associate/shift/team manager is not.
    ("entry", re.compile(r"(?<![a-z])(assistant|associate|shift|trainee)\s+"
                         r"(manager|supervisor|lead)(?![a-z])")),
    # Everything else that manages people or a shift: mid. "Restaurant
    # Manager", "Engineering Manager", "Team Lead", "Shift Supervisor".
    # "Lead Generation Specialist" is a sales job, not a lead.
    ("mid", re.compile(r"(?<![a-z])(manager|mgr|supervisor|lead(?!\s+gen)|foreman|"
                       r"crew chief)(?![a-z])")),
)

# Years a level normally implies, used only when the posting names no number.
_LEVEL_YEARS: Dict[str, int] = {
    "intern": 0, "entry": 0, "mid": 3, "senior": 5, "staff": 8,
    "principal": 11, "director": 10, "executive": 12,
}

# Ordinal seniority bands, used to compare a resume's title level against the
# posting's. Inserting `intern` at the bottom shifts every band by one and so
# leaves every EXISTING gap unchanged; only comparisons against `intern` are
# new.
_LEVEL_ORDER: Dict[str, int] = {name: i for i, name in enumerate(LEVELS)}
# Bands where a two-plus-band under-level is a genuine screen-out signal, not
# just a stretch.
_SENIOR_PLUS: frozenset = frozenset({"senior", "staff", "principal",
                                     "director", "executive"})
# Bands an early-career candidate is actually looking at.
EARLY_CAREER_LEVELS: frozenset = frozenset({"intern", "entry"})

# Every spelling of a band we accept from a USER preference, a resume, or a
# stored document, mapped onto `LEVELS`.
#
# This map exists because of a silent zero-results bug: onboarding stores
# `user_preferences.experience_level` as "Junior", "Entry", "Mid", "Senior" -
# and "Junior" is not a value `job_postings.seniority` has ever held, so a
# filter built from it matched nothing at all. A vocabulary the writer and the
# reader do not share is not a filter, it is an outage.
_LEVEL_ALIASES: Dict[str, str] = {
    "intern": "intern", "internship": "intern", "co-op": "intern",
    "coop": "intern", "student": "intern", "trainee": "intern",

    "entry": "entry", "entry level": "entry", "entry-level": "entry",
    "entrylevel": "entry", "junior": "entry", "jr": "entry", "jnr": "entry",
    "new grad": "entry", "new graduate": "entry", "newgrad": "entry",
    "graduate": "entry", "grad": "entry", "recent graduate": "entry",
    "early career": "entry", "early-career": "entry", "associate": "entry",
    "apprentice": "entry", "fresher": "entry", "0-2": "entry",
    "beginner": "entry",

    "mid": "mid", "mid level": "mid", "mid-level": "mid", "midlevel": "mid",
    "intermediate": "mid", "experienced": "mid", "3-5": "mid",

    "senior": "senior", "sr": "senior", "senior level": "senior",
    "senior-level": "senior", "6-10": "senior",

    "staff": "staff", "architect": "staff", "expert": "staff",

    "director": "director", "principal": "director", "manager": "mid",
    "lead": "mid", "head": "executive", "executive": "executive",
    "vp": "executive", "c-level": "executive", "chief": "executive",
}


def normalize_level(value: Any) -> Optional[str]:
    """Any spelling of a seniority band -> one of `LEVELS`, or None.

    The single place a level string is interpreted. Callers that read a level
    off a user preference, a resume or a stored document go through this rather
    than lowercasing and hoping, because the writers of those three do not
    agree on spelling and never have.
    """
    key = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if not key:
        return None
    if key in LEVELS:
        return key
    if key in _LEVEL_ALIASES:
        return _LEVEL_ALIASES[key]
    # "Junior Engineer", "Entry-Level (0-2 years)": fall back to reading it as
    # a title, which is the same vocabulary by another route.
    return title_level(key)


_YEARS_IN_TITLE = re.compile(
    r"(?<![\d.])\d{1,2}\s*\+?\s*(?:(?:-|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)(?![a-z])")


# Employer level codes in titles - Netflix "(L5)", Meta "E4", Apple "ICT3".
# Their meaning is the EMPLOYER's: an L5 is senior at Netflix and Google but
# mid at Amazon, so they are read only for employers whose ladder is known.
_LADDER_CODE = re.compile(r"(?<![a-z0-9])(ict|ic|l|e)\s?-?(\d{1,2})(?![a-z0-9])")
_LADDERS: Dict[str, Dict[str, Dict[int, str]]] = {
    "google": {"l": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal", 8: "principal"}},
    "netflix": {"l": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal"}},
    "meta": {"e": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal"},
             "ic": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal"}},
    "amazon": {"l": {4: "entry", 5: "mid", 6: "senior", 7: "principal", 8: "principal"}},
    "apple": {"ict": {2: "entry", 3: "mid", 4: "senior", 5: "staff", 6: "principal"}},
    "uber": {"l": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal"}},
    "lyft": {"l": {3: "entry", 4: "mid", 5: "senior", 6: "staff", 7: "principal"}},
}
_LADDER_ALIASES = {"alphabet": "google", "facebook": "meta", "aws": "amazon",
                   "amazon web services": "amazon"}


def _ladder_for(employer: Any) -> Optional[Dict[str, Dict[int, str]]]:
    name = _norm(employer)
    for alias, key in _LADDER_ALIASES.items():
        if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", name):
            return _LADDERS[key]
    for key, ladder in _LADDERS.items():
        if re.search(rf"(?<![a-z]){key}(?![a-z])", name):
            return ladder
    return None


def employer_ladder_level(title: Any, employer: Any) -> Optional[str]:
    """The band an employer's own level code in the title states, or None."""
    ladder = _ladder_for(employer)
    if not ladder:
        return None
    for m in _LADDER_CODE.finditer(_norm(title)):
        band = ladder.get(m.group(1), {}).get(int(m.group(2)))
        if band:
            return band
    return None


# Banks print a CORPORATE title, and theirs do not mean what the words mean
# anywhere else: a Vice President at Goldman Sachs or JPMorgan is a senior
# individual contributor with six to ten years, not an officer of the firm.
# Read by the general rules every such posting was `executive`, so it was
# hidden from exactly the senior engineers it is for. Named employers only.
_BANK_EMPLOYER = re.compile(
    r"(?<![a-z])(goldman sachs|jpmorgan|jp morgan|j p morgan|morgan stanley|"
    r"citi|citigroup|citibank|bank of america|merrill lynch|barclays|"
    r"deutsche bank|ubs|credit suisse|wells fargo|bny|bny mellon|"
    r"bank of new york|state street|blackrock|nomura|hsbc|bnp paribas|"
    r"societe generale|northern trust|rbc|royal bank of canada)(?![a-z])")
_BANK_ABOVE_VP = re.compile(
    r"(?<![a-z])(senior vice president|executive vice president|svp|evp|"
    r"chief|head of|managing director|president and|global head)(?![a-z])")
_BANK_AVP = re.compile(r"(?<![a-z])(assistant vice president|avp)(?![a-z])")
_BANK_VP = re.compile(r"(?<![a-z])(vice president|vp)(?![a-z])")
_BANK_ED = re.compile(r"(?<![a-z])executive director(?![a-z])")


def bank_title_level(title: Any, employer: Any) -> Optional[str]:
    """The band a bank's corporate title states, or None."""
    if not _BANK_EMPLOYER.search(_norm(employer)):
        return None
    text = _norm(title)
    if _BANK_ABOVE_VP.search(text):
        return None
    if _BANK_AVP.search(text):
        return "mid"
    if _BANK_VP.search(text):
        return "senior"
    if _BANK_ED.search(text):
        return "staff"
    return None


def level_with_employer(level: Any, title: Any, employer: Any,
                        required_years: Any) -> Any:
    """`level`, unless the title carries the employer's own level code - that
    is the stated level, raised (never lowered) by the years asked for."""
    stated = employer_ladder_level(title, employer)
    if not stated:
        # A bank's corporate title corrects the MISREADING ("Vice President"
        # as an executive) and fills a blank. It does not overrule a level the
        # title states in ordinary words: "Senior Analyst, AVP" stays senior.
        if level in (None, "", "unknown", "executive", "director"):
            stated = bank_title_level(title, employer)
    if not stated:
        return level
    by_years = _level_from_years(required_years)
    if by_years and stated in _YEARS_CAN_RAISE \
            and _LEVEL_ORDER[by_years] > _LEVEL_ORDER[stated]:
        return by_years
    return stated


_STUDENT_ROLE = re.compile(
    r"(?<![a-z])(intern|interns|internship|co ?op|apprentice\w*|trainee|student|"
    r"(graduate|research|teaching|service)\s+assistant\w*|assistantship|"
    r"fellow|fellowship)(?![a-z])")


def early_career_only(titles: Sequence[Any]) -> bool:
    """True when the resume names roles and EVERY one was held as a student or
    trainee: internships, co-ops, apprenticeships, graduate assistantships.

    Their months still count as experience (`_resume_months` says why). What
    they cannot do is make someone mid-level. A Master's student with an
    internship, a trainee year and two assistantships sums to ~46 months, and
    the years ladder put them on the MID board by default - where new-grad
    postings, the ones they are applying to, were filtered out. One regular
    role anywhere ("Software Engineer, Contract") and the ladder applies as
    before.
    """
    named = [_norm(t) for t in titles or [] if str(t or "").strip()]
    return bool(named) and all(_STUDENT_ROLE.search(t) for t in named)


def title_level(title: Any) -> Optional[str]:
    """The band a TITLE states, or None when it states none.

    None is a real answer and is never coerced to `mid`: "Software Engineer",
    "Data Analyst" and "Registered Nurse" carry no marker, and that is most of
    the market. `level_from_signals` resolves those from the description.
    """
    t = _norm(title)
    if not t.strip():
        return None
    # A count of years is not a rung: "Mechanical Engineer (M.S. + 3 years of
    # consulting experience)" read `senior` off the bare 3 (live, 2026-10-02).
    # `level_from_signals` still reads those years - as years.
    t = _YEARS_IN_TITLE.sub(" ", t)
    # I&C is instrumentation and controls. Preserve any separate grade
    # after the occupation, e.g. "I&C Engineer II".
    if "&" in t:
        t = re.sub(r"\bi\s*&\s*c\b", "instrumentation and controls", t)
    if "mgr" in t:
        t = re.sub(r"\bmgr\b\.?", "manager", t)
    # Demotions and promotions that the ordered scan below would get wrong.
    if _JUNIOR_WORD_IS_SENIOR.search(t):
        return "director" if re.search(
            r"(?<![a-z])(assistant|associate|deputy)\s+"
            r"(vice president|vp|president|chief|dean|general counsel)"
            r"(?![a-z])", t) else "senior"
    if _SENIOR_WORD_IS_TRAINEE.search(t):
        return "entry"
    staff_is_rank_and_file = bool(_STAFF_IS_RANK_AND_FILE.search(t))
    staff_is_mts = bool(_STAFF_IS_MTS.search(t))

    for level, rx in _LEVEL_PATTERNS:
        if level == "staff" and (staff_is_rank_and_file or staff_is_mts):
            # "Staff Nurse" is not the staff band. Keep scanning: a genuine
            # marker later in the title still wins, and otherwise the
            # management scan below or `None` answers.
            continue
        if rx.search(t):
            return level
    for level, rx in _MANAGER_LEVEL:
        if rx.search(t):
            return level
    return jd_level_evidence.localized_title_level(t)


# Phrases in a BODY that state an early-career target even when the title does
# not. Deliberately narrow: each one is an employer saying the quiet part out
# loud, not an inference from tone.
_EARLY_CAREER_JD = re.compile(
    r"(new\s?grad(uate)?s?|recent\s+grad(uate)?|graduating\s+(senior|student)|"
    r"campus\s+(hire|recruit)|early[ -]in[ -]career|early\s+career\s+program|"
    r"entry[ -]?level|no\s+prior\s+experience|no\s+experience\s+required|"
    r"0\s*[-to]{1,3}\s*2\s+years|1\s*[-to]{1,3}\s*2\s+years|"
    r"less\s+than\s+(one|two|1|2)\s+years?)")
# The posting saying in words what level the ROLE is, read only when the title
# states none and no years are stated (harshith's board and the all-users
# audit, 2026-11-05). Each was measured against the band stated years give on
# 30,000 corpus JDs (`scripts/eval_level_hints.py`): "looking for a senior
# data engineer" / "as a senior full stack developer, you will" agree 74%,
# one band off 21%, opposite end 5% - the same evidence a "Senior" title is,
# so it is the stated level. "Early-career engineers" in general (63%, 26%
# opposite: "train early-career engineers") was too loose; only the role
# describing ITSELF is kept.
_ROLE_NOUN = (r"(?:engineer|developer|scientist|analyst|architect|designer|consultant|"
              r"contributor|sdet|administrator|specialist|programmer|technologist|researcher)s?(?![a-z])")
_ROLE_ADJ = (r"(?:(?:highly|very|strong|talented|seasoned|motivated|skilled|driven|passionate|"
             r"hands[- ]on|proven|exceptional)\s+)*")
_NOT_A_ROLE = (r"(?!(?:leaders?|leadership|management|managers?|executives?|stakeholders?|vice|"
               r"directors?|partners?|level|team|members?|staff|engineering|technical)(?![a-z]))")
_SENIOR_ROLE_JD = re.compile(
    r"(?:(?:looking for|seeking|hiring|searching for|in search of|recruiting|need) (?:a|an) |"
    r"(?:(?<![a-z])as|you will be|you'll be|you are|role of|ideal candidate is|candidate will be) (?:a|an|our) )"
    + _ROLE_ADJ + r"senior " + _NOT_A_ROLE + r"(?:[a-z+#./-]+ ){0,3}?" + _ROLE_NOUN)
_EARLY_CAREER_ROLE_JD = re.compile(
    r"(?:this|the) early[- ]career (?:role|position|opportunity|program)(?![a-z])|"
    r"(?:role|position|opportunity) (?:is )?(?:ideal |designed |intended |perfect |great |well[- ]suited )?"
    r"for (?:an? )?early[- ]career (?:candidates?|engineers?|professionals?|talent|applicants?)(?![a-z])|"
    r"suits an? early[- ]career|"
    r"(?:ideal|great|perfect|well[- ]suited|designed) for (?:an? )?(?:recent (?:college |university )?graduates?|"
    r"new grad(?:uate)?s?|early[- ]career (?:candidates?|engineers?|professionals?))(?![a-z])")
#: A level FIELD ("Job Level / Entry Level" in Workday metadata), anywhere in
#: the body: those fields often sit past the first 4,000 characters (Airbus).
_ENTRY_LEVEL_FIELD = re.compile(
    r"(?:^|\n)\s*(?:[-*•·|]\s*)?(?:(?:job|career|experience|position) level\s*:?\s*)?"
    r"entry[- ]level\s*(?:\n|$)")
# Whole metadata fields only. A mention of senior teammates or a listing
# spanning several bands is not a level for this role.
_LEVEL_FIELD = re.compile(
    r"(?m)^[ \t]*(?:[-*•·|][ \t]*)?(?:job|experience|career|position|seniority) level"
    r"[ \t]*:?[ \t]*(?:\n[ \t]*)?(junior|entry|mid|intermediate|senior|staff|principal)"
    r"(?:[- ]level)?[ \t]*$")
_FIELD_BANDS = {"junior": "entry", "intermediate": "mid"}
_INTERN_JD = re.compile(r"\b(?:internship|intern\s+program|co[ -]?op\s+(?:program|term)|"
                        r"summer\s+internship|currently\s+enrolled)\b")
_PRIOR_INTERNSHIP = re.compile(
    r"\b(?:including|includes?|prior|previous|past|completed|excluding|through|from)\s+"
    r"(?:an? |any |paid |summer )?internships?\b|"
    r"\binternships? (?:experience|counts?|included|accepted|preferred|qualifies|required)\b")

# Years -> band, for a posting whose TITLE names no level. The bands match
# `_LEVEL_YEARS` read backwards, so `level_from_signals` and `_score_experience`
# cannot disagree about what "5 years" means.
#: A years-only reading stops at `staff`. Years cannot distinguish a
#: Principal IC from a Director — that distinction is about the LADDER, which
#: only the title states — so a posting that names no level and asks for 12
#: years is `staff`, not a guess between two different jobs.
_YEARS_TO_LEVEL: Sequence[Tuple[int, str]] = (
    (2, "entry"), (4, "mid"), (7, "senior"), (9, "staff"),
)


def level_from_signals(title: Any, *, description: Any = "",
                       required_years: Any = None, employer: Any = None) -> Optional[str]:
    """The same level used by inventory normalization and full extraction."""
    return _read_level(title, description, required_years, employer).level


def _engineering_entry_route(title, body):
    """Do not impose senior requirements on a separate advertised junior route."""
    if not re.search(r"\bengineer\b", title) or not re.search(
            r"\b(?:i\s*/\s*ii|entry[ ,/-]+(?:staff|senior)|associate\s*[-–]\s*principal)\b", title):
        return None
    section = re.search(r"(?m)^[ \t]*(?:engineer i|entry engineer level|"
                        r"engineer(?:/engineering technologist)? associate)\b", body)
    if not section:
        return None
    block = re.split(r"(?m)^\s*(?:engineer ii|(?:staff|senior|principal) engineer|"
                     r"engineer/engineering technologist|similar jobs|related jobs)\b",
                     body[section.end():section.end() + 550], maxsplit=1)[0]
    if re.search(r"\bentry[ -]level position for new graduates\b", block):
        return jd_level_evidence.Evidence("entry", 0)
    match = re.search(r"(?<![\d.])0(\s*[-–]\s*2|\+)?\s+years? (?:of )?"
                      r"(?:relevant )?(?:engineering )?experience\b", block)
    if match:
        return jd_level_evidence.Evidence("entry", 0, 2 if "2" in (match[1] or "") else None)
    return None


def _read_level(title, description, required_years, employer=None):
    if description and "engineer" in str(title).lower():
        route = _engineering_entry_route(_norm(title), _norm(description))
        if route:
            return route
    primary = _primary_level(title, description=description, required_years=required_years,
                             employer=employer)
    if primary or not description:
        return jd_level_evidence.Evidence(primary)
    body = _norm(description)
    # An explicit conflict is not a missing statement.
    if (len({_FIELD_BANDS.get(v, v) for v in _LEVEL_FIELD.findall(body)}) > 1
            or _EARLY_CAREER_ROLE_JD.search(body[:4000]) or _ENTRY_LEVEL_FIELD.search(body)):
        return jd_level_evidence.Evidence()
    return jd_level_evidence.read(_norm(title), body)


def _primary_level(title: Any, *, description: Any = "",
                   required_years: Any = None, employer: Any = None) -> Optional[str]:
    """The band, resolved from every signal available, or None.

    Title first, because a stated level is the employer's own answer. Then the
    body, then the years the posting asks for.

    Why this exists: on the live corpus 134,467 of 284,416 postings (47%) had
    `seniority: unknown` because the title was the ONLY input, while
    `requirements.required_years` was already extracted and sitting on the same
    document. Reading a band off "minimum 2 years of experience" is not a guess
    - it is the posting's own requirement, restated in the vocabulary the feed
    filters on.
    """
    stated = employer_ladder_level(title, employer) or title_level(title)
    if stated == "intern":
        # An internship that mentions "3 years of coursework" is still an
        # internship; years never move a posting out of this band.
        return stated

    body = _norm(description)
    # The WHOLE body for years: requirements sections sit at the end of long
    # descriptions, and the old 4,000-character window cut them off.
    years = _max_known(required_years, _required_years(body) if body else None,
                       _required_years(_norm(title)))
    by_years = _level_from_years(years)

    if not stated and body:
        fields = {_FIELD_BANDS.get(v, v) for v in _LEVEL_FIELD.findall(body)}
        if len(fields) == 1:
            stated = fields.pop()
    if stated:
        # The employer's word for the level, RAISED - never lowered - by the
        # years the same posting asks for. "Associate Engineer, 6+ years" and
        # "Program Manager 2, 8 years" are not entry roles whatever the title
        # says; "Senior Engineer, 2+ years" is still senior.
        if by_years and _LEVEL_ORDER[by_years] > _LEVEL_ORDER[stated] \
                and stated in _YEARS_CAN_RAISE:
            return by_years
        return stated

    # Body phrases only where the posting states no years that contradict
    # them. "We hire new grads across many teams" and "we also run a summer
    # internship program" are boilerplate on senior postings; a stated
    # "5+ years" is the requirement. The phrase window stays at 4,000
    # characters, where a posting describes its OWN audience; benefits and
    # EEO sections further down mention internships in general.
    hint_window = body[:4000]
    if hint_window:
        if (years is None or years <= 1) and _INTERN_JD.search(
                _PRIOR_INTERNSHIP.sub(" ", hint_window) if "internship" in hint_window else hint_window):
            return "intern"
        if _EARLY_CAREER_JD.search(hint_window) and (years is None or years <= 2):
            return "entry"
    early = bool(_EARLY_CAREER_ROLE_JD.search(hint_window) or _ENTRY_LEVEL_FIELD.search(body)) \
        if body else False
    senior = bool(years is None and hint_window and _SENIOR_ROLE_JD.search(hint_window))
    # Both said: the posting contradicts itself, and unknown is the honest answer.
    if early and not senior and (years is None or years <= 2):
        return "entry"
    if senior and not early:
        return "senior"
    # `_level_from_years` is the same ladder the RESUME side reads, so a
    # posting's "3+ years" and a candidate's three years resolve to the same
    # word. Years alone top out at `staff` there: "12+ years" is not evidence
    # of an executive posting - it is evidence of a senior one - and reading
    # it as `executive` put ordinary senior engineering roles three bands
    # above where they belong, which is a three-band `level_gap` against
    # every candidate who applied.
    return by_years


#: Title bands that stated years may raise. The IC ladder up to staff, where
#: years themselves top out. Management and executive bands are about the
#: ladder, which only a title states, so years never touch them.
_YEARS_CAN_RAISE = frozenset({"entry", "mid", "senior"})


def _max_known(*values: Any) -> Optional[int]:
    known = []
    for v in values:
        try:
            if v is not None:
                known.append(int(v))
        except (TypeError, ValueError):
            continue
    return max(known) if known else None


# ---------------------------------------------------------------------------
# Requirement section detection
# ---------------------------------------------------------------------------

_PREFERRED_HEAD = re.compile(
    r"(preferred|nice to have|nice-to-have|bonus|a plus|pluses|desired|"
    r"good to have|great to have|additional qualifications|extra credit|"
    r"we'd love|would be a plus|preferred qualifications)")
_REQUIRED_HEAD = re.compile(
    r"(minimum qualifications|basic qualifications|required qualifications|"
    r"requirements|required skills|must have|must-have|essential|"
    r"what you'll need|what you will need|who you are|qualifications|"
    r"what we're looking for|you have|you should have|responsibilities)")

_YEARS_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:to|-|or more|or more years)?\s*(?:\d{1,2})?\s*"
    r"(?:\+)?\s*years?(?:'|\s+of)?\s*(?:[a-z ]{0,30}?)?experience")

_REMOTE_RE = re.compile(r"(fully remote|100% remote|remote first|remote-first|"
                        r"work from home|remote position|remote role|remote opportunity|"
                        r"\bremote\b)")
_ONSITE_RE = re.compile(r"(on site|on-site|onsite|in office|in-office|"
                        r"in person|in-person|must relocate|relocation required)")
_HYBRID_RE = re.compile(r"hybrid")

# RESUME side only: an education line, where a bare "MS" really is a degree. A
# JD is read by `jd_profile.read_education`, because a whole posting is full of
# "MS Teams", "Bethesda, MD" and "scrum master". The left boundary is
# load-bearing: without it "systems" reads master's and "jobs" bachelor's.
_DEGREE_LEVELS: Sequence[Tuple[int, re.Pattern]] = (
    (4, re.compile(r"(?<![a-z])(ph\.?d|doctorate|doctoral|m\.?d\.?(?![a-z])|j\.?d\.?(?![a-z]))")),
    (3, re.compile(r"(?<![a-z])(master'?s?(?![a-z])|m\.?s\.?(?![a-z])|m\.?b\.?a|msn|m\.?eng)")),
    (2, re.compile(r"(?<![a-z])(bachelor'?s?(?![a-z])|b\.?s\.?(?![a-z])|b\.?a\.?(?![a-z])|"
                   r"undergraduate degree|bsn|b\.?tech|four year degree|4 year degree)")),
    (1, re.compile(r"(?<![a-z])(associate'?s? degree|a\.?a\.?s\.?(?![a-z])|diploma|"
                   r"high school|ged(?![a-z])|vocational)")),
)

# Mandatory credentials: the JD trigger, the resume evidence, and
# `role_evidence` - a pattern over the resume's JOB TITLES that identifies
# someone who almost certainly holds the credential even though the resume
# never spells it out. `role_evidence` is matched on titles, not on the whole
# resume, precisely so that adjacent-but-different roles do not inherit it: a
# certified nursing assistant works in nursing and definitively does NOT hold
# an RN license, so that resume must be gated, while a charge nurse who simply
# omitted the licence line must not be.
_CPC = re.compile(r"\b(?:cpc|certified professional coder)\b")
_CPC_MANDATORY = re.compile(
    r"\b(?:must (?:have|hold|possess) (?:an? )?(?:active |current )?cpc|"
    r"cpc (?:certification )?(?:is )?required)\b")
_CPC_ALTERNATIVE = re.compile(
    r"\b(?:ccs|coc|cic|crc|rhit|rhia|equivalent|within|preferred|optional|"
    r"not required|or|upon hire|after hire|eligible to obtain)\b")


def _requires_cpc(required: str) -> bool:
    """Gate only explicit current CPC requirements in medical coding jobs."""
    lines = [line.strip(" -•*") for line in required.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if not _CPC.search(line):
            continue
        adjacent = " ".join(lines[max(0, i - 1):i + 2])
        if (_CPC_ALTERNATIVE.search(line) or re.search(r"\b(?:ccs|coc|cic|rhit|rhia)\b", adjacent)
                or (i and lines[i - 1].endswith((" or", "/", "one of:")))
                or (i + 1 < len(lines) and lines[i + 1].startswith(("or ", "within ", "preferred")))):
            continue
        if _CPC_MANDATORY.search(line):
            return True
        if (re.fullmatch(r"certified professional coder \(cpc\)[.]?", line)
                and re.search(r"(?m)^(?:minimum |required )?(?:requirements|qualifications):?$",
                              "\n".join(lines[:i]))):
            return True
    return False


LICENSE_RULES: Sequence[Dict[str, Any]] = (
    {
        "key": "cpc",
        "label": "Certified Professional Coder (CPC) credential",
        "jd": _CPC,
        "resume": _CPC,
    },
    {
        "key": "rn_license",
        "label": "Registered nurse license",
        "jd": re.compile(r"(rn license|registered nurse license|current rn|active rn|"
                         r"licensed registered nurse|nclex|unencumbered rn|"
                         r"valid rn|rn licensure|compact license)"),
        "resume": re.compile(r"((?<![a-z])rn(?![a-z])|registered nurse|nclex|nursing license|"
                             r"licensure|bsn|adn(?![a-z]))"),
        "role_evidence": re.compile(
            r"(registered nurse|staff nurse|charge nurse|nurse practitioner|"
            r"nurse manager|clinical nurse|(?<![a-z])rn(?![a-z]))"),
    },
    {
        "key": "cpa_license",
        "label": "CPA license",
        "jd": re.compile(r"(cpa license|cpa certification|certified public accountant|"
                         r"active cpa|cpa required|cpa credential)"),
        "resume": re.compile(r"(cpa(?![a-z])|certified public accountant)"),
        # No unstated case: an accountant either holds a CPA or does not, and
        # the resume of someone who holds one says so.
        "role_evidence": None,
    },
    {
        "key": "bar_admission",
        "label": "Bar admission",
        "jd": re.compile(r"(bar admission|admitted to the bar|licensed attorney|"
                         r"member of the state bar|active bar license|jd required)"),
        "resume": re.compile(r"(bar admission|admitted to the bar|state bar|"
                             r"licensed attorney|j\.?d\.?(?![a-z]))"),
        "role_evidence": re.compile(r"(attorney|lawyer|counsel)"),
    },
    {
        "key": "teaching_license",
        "label": "State teaching license",
        "jd": re.compile(r"(teaching license|teaching certification|teaching credential|"
                         r"state certification to teach|certified teacher|"
                         r"valid teaching certificate)"),
        "resume": re.compile(r"(teaching license|teaching certification|"
                             r"teaching credential|certified teacher|"
                             r"state certified|licensed teacher)"),
        "role_evidence": re.compile(
            r"(teacher|instructor|educator|professor|lecturer)"),
    },
    {
        "key": "cdl",
        "label": "Commercial driver license",
        "jd": re.compile(r"(cdl(?![a-z])|commercial driver'?s? license)"),
        "resume": re.compile(r"(cdl(?![a-z])|commercial driver'?s? license)"),
        "role_evidence": re.compile(r"(driver|chauffeur|operator)"),
    },
    {
        "key": "pe_license",
        "label": "Professional engineer license",
        "jd": re.compile(r"(pe license|professional engineer license|licensed pe|"
                         r"p\.e\. license)"),
        "resume": re.compile(r"(pe license|professional engineer|p\.e\.(?![a-z]))"),
        "role_evidence": None,
    },
    {
        "key": "pharmacist_license",
        "label": "Pharmacist license",
        "jd": re.compile(r"(pharmacist license|licensed pharmacist|pharmd required|"
                         r"registered pharmacist)"),
        "resume": re.compile(r"(pharmacist|pharm\.?d)"),
        "role_evidence": re.compile(r"(pharmacist|pharm\.?d)"),
    },
)

# Widened in 2.2. The 2.1 pattern read only the phrasings that name a
# clearance the candidate ALREADY holds, and the defence-and-federal half of
# the inventory does not write it that way: "must be able to obtain and
# maintain a security clearance", "clearance eligible", "US Person as defined
# by ITAR", "subject to export control regulations (EAR/ITAR)", "position
# requires the ability to obtain a Public Trust". Every one of those is a
# stated requirement a reader needs to see, and every one of them was silent.
#
# This flag never penalises anyone: `_hard_constraints` records an unstated
# clearance as `status: "unknown"` with NO cap (a résumé cannot contradict a
# clearance requirement). Widening it therefore only ever SURFACES a
# requirement earlier, which is the whole purpose of the field.
_CLEARANCE_JD = re.compile(
    r"(security clearance|ts/sci|top[ -]secret|secret clearance|"
    r"active clearance|public trust|polygraph|dod clearance|"
    r"q clearance|l clearance|"
    r"(?:obtain|acquire|qualify for|be eligible for)\s+(?:and maintain\s+)?"
    r"(?:a|an|the)?\s*(?:u\.?s\.?\s+)?(?:government|dod|federal)?\s*"
    r"(?:security\s+)?clearance|"
    r"clearance[ -]eligible|eligible for (?:a )?clearance|"
    # A BARE "clearance required" IS DELIBERATELY NOT HERE. Measured on 4,000
    # live bodies, it is a FORM LABEL far more often than a requirement:
    # "government clearance required? no", "government clearance required?"
    # with no answer at all, and "minimum clearance required to start: none".
    # Every genuine statement carries a qualifier that one of the other
    # alternatives already reads ("security clearance", "TS/SCI", "active
    # clearance", "public trust", "obtain a clearance", "clearance eligible"),
    # so dropping it costs recall nothing measurable and removes 100% of the
    # false positives it produced.
    r"must (?:be able to )?(?:hold|obtain) a clearance|"
    # Left boundary is load-bearing: without it "indigenous persons" matches
    # "us persons".
    r"(?<![a-z])u\.?s\.? person(?:s)?(?: as defined)?|(?<![a-z])us person(?:s)?|"
    # `\bear\b` on its own would match the English word. Only the paired or
    # qualified forms of the Export Administration Regulations are read.
    # "Import/export control" is also a customs clerk's whole job, so an export
    # rule only counts next to who may do the work.
    r"subject to[^.\n]{0,60}(?:export|\bitar\b)|"
    r"export[ -]control(?:led|s)?[^.\n]{0,120}(?:u\.?s\.? person|citizen|permanent resident)|"
    r"(?:u\.?s\.? person|citizen|permanent resident)[^.\n]{0,120}export[ -]control|"
    # ITAR likewise: running a company's ITAR compliance is not being restricted
    # by it, so the rule must say something about the applicant.
    r"\bitar\b[^.\n]{0,160}(?:u\.?s\.? person|citizen|permanent resident|must|required|eligib)|"
    r"(?:u\.?s\.? person|citizen|permanent resident|must|required|eligib)[^.\n]{0,160}\bitar\b|"
    r"\bear\b\s+(?:regulation|requirement|restriction)|"
    r"government contract requires|federal contract requires|"
    r"national agency check|suitability determination)")
_CLEARANCE_RESUME = re.compile(
    r"(security clearance|ts/sci|top[ -]secret|secret clearance|"
    r"active clearance|public trust|polygraph|cleared to|"
    r"clearance[ -]eligible|dod clearance|q clearance|l clearance)")

# Widened in 2.2 for the same reason: the 2.1 pattern missed the spellings
# employers and staffing firms actually use. "must be authorized to work in the
# US without sponsorship now or in the future", "no C2C", "no third party
# candidates", "OPT/CPT candidates are not eligible", "must be a Green Card
# holder or US Citizen", "permanent work authorization required". All of these
# are the employer STATING a restriction, which is exactly what this flag
# means.
#
# Note the asymmetry this preserves: the flag alone never costs a candidate
# anything. `_hard_constraints` caps the score ONLY when the flag meets a
# résumé that states it needs sponsorship (`_WORKAUTH_RESUME_NEEDS`);
# otherwise it records `status: "unknown"` with no cap. Silence is never a
# mismatch.
_WORKAUTH_JD = re.compile(
    r"(no visa sponsorship|not (?:able|willing) to sponsor|"
    r"un(?:able|willing) to (?:provide |offer )?(?:visa )?sponsor|"
    # The sponsorship noun is MANDATORY here. An earlier draft allowed
    # "does not (provide|offer)" with an optional object, which matched "does
    # not provide relocation assistance" and would have flagged thousands of
    # postings that say nothing about work authorization at all.
    r"without sponsorship|does not (?:provide|offer|sponsor)\s+"
    r"(?:visa\s+|employment\s+|immigration\s+)?sponsorship|"
    r"does not sponsor\b|"
    # The negation and the noun in the same clause, with the object allowed to
    # sit between them ("we do not offer relocation or sponsorship"). Bounded
    # to 40 characters and stopped at a sentence break so the negation cannot
    # reach across into an unrelated sentence.
    r"(?:do(?:es)? not|will not|cannot|can ?not|are unable to|is unable to)\s+"
    r"(?:provide|offer|consider|support)[^.\n]{0,40}?sponsorship|"
    r"will not (?:provide|offer|consider)\s+(?:visa\s+)?sponsorship|"
    r"cannot sponsor|no sponsorship|not sponsor(?:ing)?|"
    r"sponsorship (?:is )?not (?:available|offered|provided)|"
    r"must be a u\.?s\.? citizen|"
    r"u\.?s\.? citizenship (?:is )?required|citizens? only|"
    r"(?:us|u\.?s\.?) citizen(?:ship)? or (?:permanent resident|green card)|"
    r"green[ -]card holder|permanent resident(?:s)? only|"
    r"authorized to work in the (?:u\.?s\.?|united states)"
    r"(?:[^.\n]{0,60}?)(?:without (?:the need for )?(?:visa )?sponsorship|"
    r"now or in the future)|"
    r"permanent (?:us |u\.?s\.? )?work authorization|"
    r"no (?:c2c|corp[ -]to[ -]corp|third[ -]part(?:y|ies))|"
    r"third[ -]party (?:candidates|resumes|agencies) (?:are )?not|"
    r"no (?:opt|cpt|h1b|h-1b)|"
    r"(?:opt|cpt)(?:/(?:opt|cpt))? (?:candidates )?(?:are )?not eligible|"
    r"not eligible for (?:opt|cpt|visa sponsorship)|"
    r"(?:w2|w-2) only|"
    r"government contract requires|"
    r"must be a (?:green[ -]card holder|lawful permanent resident))")
_WORKAUTH_RESUME_NEEDS = re.compile(
    r"(require[sd]? sponsorship|need sponsorship|visa sponsorship required|"
    r"f-1 opt|f1 opt|(?<![a-z])opt(?![a-z])|(?<![a-z])cpt(?![a-z])|"
    r"h-?1b (?:visa|transfer|required)|student visa)")


def resume_needs_sponsorship(text: str) -> bool:
    """CPT also means Current Procedural Terminology in clinical records."""
    text = text.lower()
    for found in _WORKAUTH_RESUME_NEEDS.finditer(text):
        if found.group() != "cpt":
            return True
        context = text[max(0, found.start() - 80):found.end() + 80]
        if re.search(r"\b(?:f-?1|visa|student|work authorization|curricular practical training)\b", context):
            return True
        if not re.search(r"\b(?:hcpcs|icd[ -]?10|coding|modifiers?|procedure codes?|medical billing)\b", context):
            return True
    return False


INDUSTRIES: Dict[str, List[str]] = {
    "healthcare": ["hospital", "clinic", "patient", "healthcare", "health care",
                   "medical center", "nursing", "clinical"],
    "finance": ["bank", "banking", "insurance", "investment", "fintech",
                "financial services", "lending", "wealth management"],
    "education": ["school", "district", "university", "college", "classroom",
                  "students", "k-12", "k12", "edtech"],
    "legal": ["law firm", "litigation", "attorney", "counsel", "legal department"],
    "government": ["federal agency", "government", "public sector", "municipal",
                   "department of"],
    "retail": ["retail", "store", "merchandise", "point of sale", "ecommerce",
               "e-commerce"],
    "manufacturing": ["manufacturing", "factory", "production line", "assembly",
                      "plant floor", "industrial"],
    "technology": ["saas", "software company", "tech company", "platform",
                   "startup", "developer tools", "cloud provider"],
    "logistics": ["logistics", "freight", "warehouse", "distribution center",
                  "supply chain", "shipping"],
    "hospitality": ["restaurant", "hotel", "hospitality", "guests", "food service"],
    "nonprofit": ["nonprofit", "non-profit", "ngo", "charitable", "donor"],
    "construction": ["construction", "job site", "contractor", "building trades"],
}

_STATE_RE = re.compile(r"(?<![A-Za-z])(a[klrz]|c[aot]|de|fl|ga|hi|i[adln]|k[sy]|la|"
                       r"m[adeinost]|n[cdehjmvy]|o[hkr]|pa|ri|s[cd]|t[nx]|ut|v[at]|"
                       r"w[aivy])(?![A-Za-z])")


# ---------------------------------------------------------------------------
# Requirement extraction
# ---------------------------------------------------------------------------

_INLINE_HEADING = re.compile(
    r"\b((?:basic|minimum|required|preferred|desired) (?:qualifications|skills(?: and experience)?)"
    r"|nice to have|additional requirements|itar requirements|responsibilities|preferred|required)\s*:")


def _split_sections(blob: str) -> Tuple[str, str]:
    """(required_region, preferred_region).

    Everything that is not under an explicit preferred heading counts as
    required. That is the conservative reading of a posting and it keeps the
    denominator honest: an employer who lists 20 asks IS harder to fit than
    one who lists 4."""
    required: List[str] = []
    preferred: List[str] = []
    mode = "required"
    # Older Greenhouse bodies were stored as a single line. Only restore
    # explicit colon-delimited headings, never a stray 'preferred' in prose.
    if ":" in blob:
        blob = _INLINE_HEADING.sub(r"\n\1:\n", blob)
    # A new mandatory sentence can follow a preferred list in flattened text.
    # Do not switch for negated phrases or the middle of an ordinary sentence.
    if "must" in blob and _PREFERRED_HEAD.search(blob):
        blob = re.sub(r"(?m)(?:^|(?<=[.!?])\s+)(?=(?:candidates? )?must (?:also )?(?:have|know|hold|be proficient in)\b)",
                      "\nrequired:\n", blob)
    for line in blob.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        head = stripped[:90]
        # A short line that names a preferred heading switches the mode; a
        # bullet that merely says "a plus" only reclassifies itself.
        is_head = is_section_heading(stripped)
        if _PREFERRED_HEAD.search(head):
            # Checked before the required heads on purpose: "preferred
            # qualifications" contains "qualifications", and reading it as a
            # required head would fold the whole nice-to-have block back into
            # the denominator.
            if is_head and not re.search(r"\b(?:years?|yrs?)\b", head):
                mode = "preferred"
            preferred.append(stripped)
            continue
        if (head == "required:" or _REQUIRED_HEAD.search(head)) and is_head:
            mode = "required"
        (preferred if mode == "preferred" else required).append(stripped)
    return "\n".join(required), "\n".join(preferred)


# One "N years" mention: the number (a range reads as its LOWER bound - "3-6
# years" asks for 3), then up to 80 characters of what the years are OF.
_HEADLINE_YEARS_RE = re.compile(
    r"(?<![\d.$])(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|to)\s*\d{1,2}\s*\+?\s*)?"
    r"(?:or\s+more\s+)?"
    # A qualifier may sit between the number and "years": "8+ overall years",
    # "5+ total years", "6 combined years" (live: NVIDIA's engineering manager).
    r"(?:(?:overall|total|combined|cumulative|full[ -]time|professional|relevant|"
    r"related|industry|progressive|post[ -]graduate)\s+)?"
    r"(?:years?|yrs?)(?![a-z])'?\s*([^\n]{0,80})")
# What makes a count of years an EXPERIENCE requirement rather than an age, a
# company's history or a degree's length.
_YEARS_CONTEXT = re.compile(
    r"experience|(?<![a-z])exp(?![a-z])|(?<![a-z])work(ing)?(?![a-z])|industry|"
    r"professional|relevant|"
    r"related|hands on|engineering|development|programming|coding|(?<![a-z])role|"
    r"position|building|leading|managing|designing|supporting|administering|"
    r"running|operating|deploying|developing|writing|delivering|owning|"
    r"implementing|architecting|maintaining|testing|analy[sz]ing|"
    r"(?<![a-z])in (a|an)(?![a-z])|(?<![a-z])as (a|an)(?![a-z])|progressive")
# Award streaks too: "voted 13 years in a row a top workplace" filed a nursing
# assistant and a maintenance assistant as `staff` in the 2026-10-02 spot check.
_YEARS_NOT_EXPERIENCE = re.compile(
    r"of age|(?<![a-z])old(?![a-z])|in business(?! development)|business for|history|founded|"
    r"anniversary|warranty|tenure|lease|coursework|of (college|school|study)|"
    r"(?<![a-z])ago(?![a-z])|in a row|consecutive|top workplace|best place|"
    r"or older|(?<![a-z])of age(?![a-z])|from (?:the )?date|of hire|"
    r"as an? (?:great|top|leading|best|trusted|proud)(?![a-z])|workplace")
# A qualification written backwards, e.g. "Linux systems programming (3+ years)".
_TECH_DURATION = re.compile(
    r"\b(?:systems? programming|programming|software (?:development|engineering)|"
    r"backend development|frontend development|web development|coding) *\(\s*$")
_YEARS_WINDOW_BEFORE = re.compile(
    r"(?:within|in|during|over|for) (?:the )?(?:past|last|previous|next|first)\s*$|"
    r"(?:at least|minimum|must be|over)\s*$(?=.*age)|(?<![a-z])age\s*$")
_PREFERRED_CUE = re.compile(
    r"prefer|nice to have|nice-to-have|(?<![a-z])bonus(?![a-z])|a plus(?![a-z])|"
    r"ideal(ly)?(?![a-z])|desired|desirable|advantageous")
_REQUIRED_CUE = re.compile(r"required|(?<![a-z])must(?![a-z])|minimum|at least")
_SENTENCE_SPLIT = re.compile(r"(?<=[.;])\s+|\s*•\s*")


def is_section_heading(line: str) -> bool:
    """A heading, not a bullet that happens to contain "preferred". Treating
    "- Prior closing experience strongly preferred" as one filed the rest of the
    posting, degree requirement included, as nice-to-have."""
    text = line.strip()
    if not text or len(text) > 90 or text[0] in "-•*·–—" or "," in text or text.endswith("."):
        return False
    return len(text.split()) <= 8 or text.endswith(":")


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
                 "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15}
_NUMBER_WORD = "|".join(_NUMBER_WORDS)
# "two (2) years", "ten (10) years". The parenthetical is the same number twice.
_NUMBER_IN_PARENS = re.compile(rf"(?<![a-z])({_NUMBER_WORD})\s*\(\d{{1,2}}\)")
# "five years", "one to four years". Only ahead of "year", so "one of the top
# ten teams" stays text.
_NUMBER_BEFORE_YEARS = re.compile(
    rf"(?<![a-z])({_NUMBER_WORD})(\s*(?:\+|or more\s+|plus\s+)?(?:(?:to|-)\s*"
    rf"(?:{_NUMBER_WORD}|\d{{1,2}})\s*)?(?:years?|yrs?)(?![a-z]))")
_NUMBER_AFTER_TO = re.compile(rf"(\d\s*(?:to|-)\s*)({_NUMBER_WORD})(?![a-z])")
# A posting that prices each degree in years names its bachelor's path outright:
# "Bachelor's + 7 years; associate's + 9" asks for seven, and the larger number
# is the price of NOT having the degree.
_BACHELOR_PATH_YEARS = re.compile(
    r"(?<![a-z])(?:bachelor'?s?|b\.?s\.?|b\.?a\.?)(?![a-z])[^\n.;]{0,50}?"
    r"(?<![\d.$])(\d{1,2})\s*\+?\s*(?:years?|yrs?)(?![a-z])")


# What a preference word qualifies decides whether the NUMBER is preferred.
# "1-3 years of sales, preferably in B2B" prefers the field, and "+3 years
# (ideal)" states a target. "3-6 years, preferred" closes on the cue, so it covers
# the whole sentence.
# A way around the requirement, whose number is the price of not meeting it.
_YEARS_ALTERNATE_PATH = re.compile(
    r"^in lieu|substitut|will meet|(?<![a-z])no degree(?![a-z])|^or(?![a-z])(?!.*bachelor)|"
    # "Bachelor's degree or 4+ years": the years stand in for the degree.
    r"(?:degree|diploma|program[^.\n]{0,70}),?\s+or\s+\d{1,2}\s*\+?\s*(?:or more\s+)?(?:years?|yrs?)")
# Everything after this is the way around the requirement stated before it.
_YEARS_LIEU_TAIL = re.compile(r",?\s*(?:or\s+)?in lieu of.*$")
# A parenthetical that names a way around the DEGREE is an aside, not the
# requirement: "Bachelor's with 2-6 years of experience (additional experience
# may substitute for degree)" asks for two years. Only the aside is dropped; the
# old rule skipped the whole sentence on the word "substitute" (Leidos, live
# 2026-11-05). "(or 4 years in lieu of a degree)" goes with its number.
# "(u.s. or foreign equivalent)" is one word, not two sentence ends: split on
# its dots, Red Hat's "...and two (2) years of experience" became a sentence
# starting "or" and read as the degree's alternative (live, 2026-11-05).
#: Only the "(u.s. or foreign equivalent)" form: protecting every "u.s." glued
#: an OT posting's "...U.S. Public Health Service ... 1977 Have at least one
#: year's experience" onto the alternative path before it and lost its 1 year.
_US_ABBREV = re.compile(r"\(u\.s\.(?:a\.)?(?= or )")
# Bullets glued without a newline: "...in lieu of a degree 1+ years of
# experience in full stack". The lieu tail ate the real requirement after it
# (SpaceX, five postings on one board). A number right after the phrase
# starts a new requirement.
_LIEU_GLUED = re.compile(
    r"(?<=[a-z0-9)] )(in lieu of (?:a |an |the )?(?:[a-z'/-]+ ){0,3}?(?:degree|diploma|education))\s+(?=\d)")
#: Only where the phrase CLOSES a clause ("...building software in lieu of a
#: degree 1+ years"); one that OPENS a clause ("; in lieu of a degree 8 years")
#: is followed by the price of not having the degree (Entergy), and the
#: lookbehind - a word right before "in lieu" - keeps those whole.
# "Qualifications: 2+ years in analytics, pricing...": no word "experience",
# but the label right before the number says what it is. Only directly after
# a requirement label, so "20+ years in business" stays company history.
_YEARS_IN_FIELD_HEAD = re.compile(
    r"(?:qualifications?|requirements?|requires?|must have|minimum(?: of)?)\s*:?\s*$")
#: Only an aside where EXPERIENCE stands in for the DEGREE. The reverse -
#: "12+ years (a Bachelor's may be substituted for 5 years)" - lowers the
#: years for degree holders, so that sentence keeps being skipped (CACI).
_YEARS_ALTERNATE_ASIDE = re.compile(
    r"\((?=[^)]*(?:experience|training|certification))[^)]*"
    r"(?:substitut\w*|considered|accepted) (?:for|in lieu of|in place of) (?:a |an |the )?(?:degree|bachelor|diploma|education)"
    r"[^)]*\)|\([^)]*in lieu of (?:a |an |the )?(?:[a-z'/-]+ ){0,2}?(?:degree|diploma|education)[^)]*\)")
_YEARS_STATED_RULE = re.compile(r"(?<![a-z])(?:minimum|requires?|must have|at least)(?![a-z])")
_FIELD_PREFERENCE = re.compile(r"prefer(?:ably|red)\s+(?:in|within|from|with|at)(?![a-z])[^.;,\n]*")
_PARENTHETICAL = re.compile(r"\([^)]*\)")
_CLOSING_PREFERENCE = re.compile(
    r"(?:preferred|desired|desirable|a plus|nice to have|advantageous)\W*$")
# Not a colon: "Preferred: 5+ years" is one clause, its label and its number.
_CLAUSE_BREAK = re.compile(r"[,;]\s+|\s+and\s+|\s+but\s+")


def _years_are_preferred(sentence: str, position: int) -> bool:
    tail = _CLAUSE_BREAK.split(sentence)[-1]
    if (_CLOSING_PREFERENCE.search(tail) and len(tail.split()) <= 3
            and not re.match(r"or\s+\S+\s+(?:preferred|desired)\b", tail)):
        return True
    start = 0
    end = len(sentence)
    for brk in _CLAUSE_BREAK.finditer(sentence):
        if brk.end() <= position:
            start = brk.end()
        elif brk.start() >= position:
            end = brk.start()
            break
    clause = _FIELD_PREFERENCE.sub("", _PARENTHETICAL.sub("", sentence[start:end]))
    return bool(_PREFERRED_CUE.search(clause))


_YEARS_WITH_BACHELOR = re.compile(
    r"(?<![\d.$])(\d{1,2})\s*\+?\s*(?:years?|yrs?) with (?:a )?(?:bachelor'?s?|b\.?s\.?)(?![a-z])")


def _digits_for_number_words(blob: str) -> str:
    def word(match: "re.Match[str]") -> str:
        return str(_NUMBER_WORDS[match.group(1)])

    blob = _NUMBER_IN_PARENS.sub(word, blob)
    blob = _NUMBER_BEFORE_YEARS.sub(lambda m: word(m) + m.group(2), blob)
    return _NUMBER_AFTER_TO.sub(
        lambda m: m.group(1) + str(_NUMBER_WORDS[m.group(2)]), blob)


# Remove only the price of substituting experience for a degree. Let both
# readers see the same text so the statistical check cannot reinstate it.
_DEGREE_SUBSTITUTE = re.compile(
    rf"\b(?:or\s+)?(?:at least\s+)?(?:\d{{1,2}}|{_NUMBER_WORD})\s*\+?\s*years?\b"
    # Do not cross a clause boundary into "or in lieu of a degree, 4 years".
    r"(?:(?!\bor\b|[\d,.;\n]).){0,70}\bin lieu of (?:a |an |the )?(?:[a-z']+\s+){0,3}degree\b", re.I)


def _required_years(blob: str, *, preferred_fallback: bool = True) -> Optional[int]:
    """The posting's HEADLINE experience requirement, in years, or None.

    The headline, not the smallest number. "5+ years of software engineering,
    2+ years with AWS" asks for five; the old reader returned the minimum over
    every match and called it two, which filed senior postings as entry and
    let the scorer believe a two-year candidate met them. Measured on live
    inventory 2026-10-02: Program Manager 2 (6-8 years), Business Intelligence
    Developer (5 years) and Software Engineer II (3+ years) all read entry.

    Required statements outrank preferred ones - "3+ required, 5+ preferred"
    asks for three - and preferred ones still count when they are the only
    statement. Degree alternatives ("8 years with a bachelor's, or 6 with a
    master's") take the larger, bachelor's path, the posting's general case.
    """
    if not blob:
        return None
    blob = _digits_for_number_words(_norm(blob))  # callers normally pass normalised text
    required: List[int] = []
    preferred: List[int] = []
    stated: List[int] = []
    mode = "required"
    for line in blob.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # Same heading rules as `_split_sections`, but decided per SENTENCE:
        # a one-line "Required: 3+ years. Preferred: 5+ years." has to split.
        if is_section_heading(stripped):
            if _PREFERRED_HEAD.search(stripped):
                mode = "preferred"
            elif _REQUIRED_HEAD.search(stripped):
                mode = "required"
        stripped = _LIEU_GLUED.sub(r"\1. ", _US_ABBREV.sub("(us", stripped))
        for sentence in _SENTENCE_SPLIT.split(stripped):
            sentence = _YEARS_LIEU_TAIL.sub("", _YEARS_ALTERNATE_ASIDE.sub("", sentence))
            if not sentence or _YEARS_ALTERNATE_PATH.search(sentence):
                continue
            for m in _HEADLINE_YEARS_RE.finditer(sentence):
                is_pref = _years_are_preferred(sentence, m.start()) or (
                    mode == "preferred" and not _REQUIRED_CUE.search(sentence))
                n = int(m.group(1))
                tail = m.group(2) or ""
                head = sentence[max(0, m.start() - 40):m.start()]
                if not 0 <= n <= 20 or _YEARS_NOT_EXPERIENCE.search(tail[:40]):
                    continue
                # A window, not a requirement: "within the past 5 years".
                if _YEARS_WINDOW_BEFORE.search(head):
                    continue
                technical_minimum = (
                    tail.startswith(")") and _TECH_DURATION.search(head)
                    and re.match(r"\d+\s*\+", m.group(0))
                    and not re.search(r"degree|coursework|stud(?:y|ies)|bachelor|master", sentence[:m.start()])
                )
                in_field = not (technical_minimum or _YEARS_CONTEXT.search(tail[:60]) or "experience" in head)
                if in_field and not (tail.lstrip().startswith("in ") and _YEARS_IN_FIELD_HEAD.search(head)):
                    continue
                # "...a plus and a minimum of 5 years": the cue touching the
                # number outranks one elsewhere in the sentence.
                near_required = bool(_REQUIRED_CUE.search(head[-20:]))
                (preferred if is_pref and not near_required else required).append(n)
                # "Minimum 1 year in IT" names a field, not the headline: it
                # counts as required but never outranks "3 to 6 years" overall.
                if not is_pref and not in_field and _YEARS_STATED_RULE.search(sentence):
                    stated.append(n)
    pool = required or (preferred if preferred_fallback else [])
    if not pool:
        return None
    # "Typically requires 10+ years" and "12+ years of architecture": the line
    # that states the rule outranks a list of what the years were spent on.
    if stated:
        pool = stated
    # Only when the bachelor's number is one the reader above accepted, so a
    # degree's length ("bachelor's, 4 years") cannot become the requirement.
    paths = [int(m.group(1)) for m in _BACHELOR_PATH_YEARS.finditer(blob)]
    paths += [int(m.group(1)) for m in _YEARS_WITH_BACHELOR.finditer(blob)]
    paths = [n for n in paths if n in pool]
    return min(paths) if paths else max(pool)


def _degree_level(blob: str) -> int:
    """0 = none stated, 1 associate/diploma, 2 bachelor, 3 master, 4 doctorate."""
    for level, rx in _DEGREE_LEVELS:
        if rx.search(blob):
            return level
    return 0


def _industries(blob: str) -> Set[str]:
    """Industries named anywhere in a blob. Used for the JOB side only.

    A posting IS about one employer's line of business, so every word in it is
    evidence about that business. A résumé is not - see `_resume_industries`.
    """
    out: Set[str] = set()
    for name, cues in INDUSTRIES.items():
        for cue in cues:
            if cue in blob:
                out.add(name)
                break
    return out


#: An EMPLOYER or a JOB TITLE naming an industry is direct evidence; a bullet
#: mentioning an industry word is weak evidence and needs corroboration.
#: One word-boundary alternation per industry, longest cue first, so
#: "clinical" and "clinic" are ONE match at ONE position rather than two
#: independent pieces of evidence for the same four letters.
_INDUSTRY_PATTERNS: Dict[str, re.Pattern] = {
    name: re.compile(
        r"(?<![a-z0-9])(?:"
        + "|".join(re.escape(c).replace(r"\ ", r"[\s\-]+")
                   for c in sorted(set(cues), key=len, reverse=True))
        + r")(?:es|s)?(?![a-z0-9])")
    for name, cues in INDUSTRIES.items()
}

_INDUSTRY_EMPLOYER_WEIGHT = 2
_INDUSTRY_BULLET_WEIGHT = 1
_INDUSTRY_MIN_WEIGHT = 2


def _resume_industries(resume: Dict[str, Any]) -> Set[str]:
    """The industries a résumé's EMPLOYMENT evidences. Employers first.

    The 2.1 reading ran `_industries` over the whole résumé - summary, skills,
    education AND project descriptions - and any noun anywhere set an
    industry. Measured on a live account: an MS Data Science new grad whose
    four PORTFOLIO PROJECTS included a clinical decision-support system, a
    counselling-therapy chatbot and a university course project was recorded
    as working in {education, healthcare, nonprofit, legal}. She has never
    worked in any of them, and the `domain` component then scored her against
    every posting on four industries she does not have.

    Industry is a fact about WHERE SOMEONE HAS WORKED, so it is read from the
    experience section and nowhere else:

    * a company name or job title naming an industry counts 2 (an employer
      called "Mercy Hospital" IS healthcare, and that is the case the
      component exists for);
    * an industry word inside a work bullet counts 1, so two independent
      mentions are needed - one incidental "clinical" in a bullet is not a
      career in healthcare;
    * projects, education, coursework, the summary and the skills block are
      NOT read at all. A project is something a person BUILT, often
      deliberately in a domain they have never been paid to work in.

    The failure mode this trades into is `unknown`, which is free:
    `_score_domain` returns `known=False` when either side is empty, so the
    component leaves the average entirely. Being wrong costs 4 of 5 points on
    every posting; knowing nothing costs zero. That is the right trade.
    """
    strong: List[str] = []
    bullets: List[str] = []
    for entry in (resume or {}).get("experience") or []:
        if not isinstance(entry, dict):
            continue
        strong.append(str(entry.get("company") or ""))
        strong.append(str(entry.get("title") or ""))
        for b in (entry.get("bullets") or []):
            bullets.append(str(b))
    strong_blob = _norm("\n".join(strong))
    bullet_blob = _norm("\n".join(bullets))
    if not strong_blob and not bullet_blob:
        return set()
    out: Set[str] = set()
    for name, rx in _INDUSTRY_PATTERNS.items():
        weight = _INDUSTRY_EMPLOYER_WEIGHT if rx.search(strong_blob) else 0
        # DISTINCT MENTIONS, by position. A plain substring scan counts
        # "clinical" twice, because `clinic` is inside it, and two cues that
        # are the same word corroborate nothing - which is exactly how one
        # incidental "clinical data feed" bullet became a healthcare career.
        weight += _INDUSTRY_BULLET_WEIGHT * len(
            {m.start() for m in rx.finditer(bullet_blob)})
        if weight >= _INDUSTRY_MIN_WEIGHT:
            out.add(name)
    return out


def _work_mode(blob: str) -> str:
    return jd_profile.read_work_mode(blob)


def _checked_work_mode(jd_text: str, combined: str) -> str:
    rule = _work_mode(combined)
    return jd_field_model.check_work_mode(jd_text, rule) if jd_text else rule


def _checked_years(jd_text: str, combined: str, required: Optional[int],
                   strict: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
    """`(required_years, strict_years)` after the second opinion. Preferred-only
    stays preferred: "2 years preferred" is not a minimum, whichever reader saw it."""
    if not jd_text:
        return required, strict
    rule = jd_profile.read_experience(combined, strict, None)["min_years"]
    value = jd_field_model.check_years(jd_text, rule)
    if value == rule or value == required:
        return required, strict
    # Months are `read_experience`'s to report; `required_years` is whole years.
    return (value, value) if isinstance(value, int) else (required, strict)


_TEAM_INTRO = re.compile(
    r"(?im)^[ \t]*who you(?:['’]ll| will) work with[ \t]*:?[ \t]*\r?\n"
    r"[\s\S]*?(?=^[ \t]*(?:what you(?:['’]ll| will) do|what we['’]re looking for|"
    r"responsibilities|qualifications)[ \t]*:?[ \t]*\r?$)")

# Keep the conjunction and the alternative together in the stored license list.
_SERIES_PAIR = re.compile(
    r"\bseries\s+7\s*(?:&|and|,|/)\s*(?:series\s+)?63\s*(?:or|/)\s*(?:series\s+)?66\b")
_SERIES_OPTIONAL = re.compile(
    r"\b(?:preferred|optional|not required|obtain|within|sponsor|willing|plus)\b")
_SERIES_KEY = "series_7_and_63_or_66"


def _holds_series_pair(text: str) -> bool:
    held = set()
    for line in text.splitlines():
        if "series" not in line or re.search(
                r"\b(?:pending|expired|studying|pursuing|preparing|planned|seeking|candidate|"
                r"obtain|not|inactive|in progress)\b", line):
            continue
        for m in re.finditer(r"\bseries\s+(?:7|63|66)\b(?:\s*(?:&|and|,|/)\s*(?:series\s+)?(?:7|63|66)\b)*", line):
            held.update(re.findall(r"\d+", m[0]))
    return "7" in held and bool(held & {"63", "66"})


# Remove recruiting contacts only from the fallback occupation signal.
_HR_CONTACT = re.compile(
    r"\b(?:contact|notify|call|email|reach out to)\s+(?:the\s+|our\s+|your\s+)?"
    r"(?:human resources|hr|talent acquisition|recruiter)\b")


@lru_cache(maxsize=512)
def _extract_requirements_cached(jd_text: str, title: str) -> Dict[str, Any]:
    blob = _norm(jd_text)
    title_blob = _norm(title)
    combined = (title_blob + "\n" + blob).strip()

    duties = _TEAM_INTRO.sub("", jd_text)
    skill_blob = _norm(duties) if duties != jd_text else blob
    # Flattened ATS exports concatenate adjacent section headings. Keep
    # legal notices out of skill extraction without discarding authorization
    # checks or qualifications that follow a notice.
    skill_blob = re.sub(r"\bqualifications(?=required:|preferred:)", "qualifications\n", skill_blob)
    skill_blob = re.sub(
        r"(?ms)^[^\n]{0,90}\bis an equal opportunity employer\b.*?"
        r"(?=^\s*(?:basic |minimum |preferred |required )?(?:qualifications|requirements|responsibilities)\b|\Z)",
        "", skill_blob)
    # Collections can be product context. Preserve explicit AR asks.
    if re.search(r"\b(?:software|full[ -]?stack|developer|technical staff|ai engineer|devops|site reliability)\b", title_blob):
        skill_blob = re.sub(r"\b(?:collections|recruiting (?:team|partner)|interview or onboarding process)\b",
                            " ", skill_blob)
        skill_blob = re.sub(r"\breporting (?:and financial systems|requirements)\b", " ", skill_blob)
    required_region, preferred_region = _split_sections(skill_blob)
    pref_skills = find_skills(preferred_region)
    req_skills = find_skills(title_blob + "\n" + required_region)
    # A second mention under preferred cannot cancel an explicit requirement.
    pref_skills = [s for s in pref_skills if s not in req_skills]
    source = "sectioned"
    if not req_skills and pref_skills:
        # A posting that only has a "nice to have" block still asks for those.
        req_skills, pref_skills, source = pref_skills, [], "preferred_only"
    if not req_skills:
        req_skills = find_skills(title_blob + "\n" + skill_blob)
        source = "whole_text" if req_skills else "none"

    licenses: List[Dict[str, Any]] = []
    if "series" in required_region and any(
            _SERIES_PAIR.search(line) and not _SERIES_OPTIONAL.search(line)
            and re.search(r"\b(?:registered|licenses?|licensed|required|must hold)\b", line)
            for line in required_region.splitlines()):
        licenses.append({"key": _SERIES_KEY, "label": "Series 7 and either Series 63 or Series 66"})
    for rule in LICENSE_RULES:
        if rule["key"] == "cpc":
            if not ("cpc" in required_region and classify_role(title) == "medical_coding"
                    and _requires_cpc(required_region)):
                continue
        elif not rule["jd"].search(combined):
            continue
        licenses.append({"key": rule["key"], "label": rule["label"]})

    experience_text = _DEGREE_SUBSTITUTE.sub("", jd_text) if "in lieu" in blob else jd_text
    years_blob = combined if experience_text == jd_text else title_blob + "\n" + _norm(experience_text)
    required_years = _required_years(years_blob)
    strict_years = _required_years(years_blob, preferred_fallback=False)
    required_years, strict_years = _checked_years(experience_text, years_blob, required_years, strict_years)
    reading = _read_level(title_blob, blob, required_years)
    if reading.minimum is not None and reading.minimum == int(reading.minimum):
        required_years = strict_years = int(reading.minimum)
    clearance_required = bool(_CLEARANCE_JD.search(combined))
    # The ONE reading of this JD. The two flags below are derived from it so
    # that the scorer, the feed and tailoring cannot disagree about a posting.
    jd = jd_profile.read_fields(combined, min_years=strict_years,
                                preferred_years=None if strict_years is not None
                                else required_years,
                                clearance_required=clearance_required,
                                find_skills=find_skills, raw_text=jd_text)
    if reading.minimum is not None:
        jd["experience"].update(min_years=reading.minimum, max_years=reading.maximum)
    # A master's degree may replace the experience attached to the
    # bachelor's path. Keep the two paths together through storage.
    alternative = re.search(
        r"\bbachelor(?:'s|s)?(?: degree)?\s*(?:\+|and|with|plus)\s*(\d{1,2})\s+"
        r"(years?|months?)(?: of)?(?: (?:relevant |related |work )?experience)?"
        r"[\s,;.-]+or[\s,;.-]+(?:an? )?master(?:'s|s)?(?: degree)?(?=[ \t]*(?:[.,;]|\n|$))",
        required_region)
    if alternative:
        amount = int(alternative[1])
        years = amount / 12 if alternative[2].startswith("month") else amount
        if 0 < years <= 15 and years == int(years) and (required_years is None or required_years <= years):
            jd["education"].update(min_level=2, masters_waives_years=True)
            required_years = jd["experience"]["min_years"] = int(years)
    if duties != jd_text:
        jd["additional_skills"] = jd_profile.read_additional_skills(
            skill_blob, find_skills(skill_blob), duties)
    specialty = engineering_specialty(title_blob, blob)
    from services import opportunity_recall

    return {
        **opportunity_recall.extract(title_blob, required_region),
        "content_hash": content_hash(jd_text, title),
        "score_version": FIT_SCORE_VERSION,
        "requirements_source": source,
        "required_skills": req_skills[:30],
        "preferred_skills": pref_skills[:20],
        "required_years": required_years,
        "required_degree_level": jd["education"]["min_level"],
        # Title first, body as fallback. 3000 chars, not 800: the first 800 are
        # almost always company boilerplate ("About us..."), so the old window
        # recovered a family for only 9% of title-unclassifiable postings
        # against 50% at 3000, measured on live inventory. Deliberately NOT the
        # whole body - benefits and EEO sections mention other professions
        # ("you will partner with our nursing staff") and would misfile the row.
        "role_family": _specialty_family(specialty) if specialty else (
            classify_role(title_blob) or classify_role(_HR_CONTACT.sub(" ", skill_blob[:3000]))),
        "engineering_specialty": specialty,
        "focus_area": role_focus.identify(title_blob, required_region),
        "enrollment_required": not re.search(
            r"\b(?:if (?:you are )?|(?:applicants|students|candidates) who are )currently enrolled"
            r".{0,65}must graduate", required_region) and bool(re.search(
            r"\b(?:(?:must be|are required to be|must remain) (?:currently )?enrolled in"
            r"|currently (?:enrolled in|pursuing) (?:an? )?(?:undergraduate |graduate )?degree"
            r"|expected to continue enrollment in)\b", required_region)),
        "citizenship_required": bool(re.search(
            r"\b(?:requires? (?:a )?u\.?s\.? citizenship|u\.?s\.? citizenship (?:is )?required"
            r"|must be a u\.?s\.? citizen)\b(?!\s*(?:,|or\b|/))", required_region)),
        # Title first, then the body, then the years the posting itself asks
        # for. Reading the level off "minimum 2 years of experience" is not an
        # inference - it is the posting's own requirement restated in the
        # vocabulary the feed filters on, and it is why `job_level` is now
        # answerable for postings whose title carries no marker (most of them).
        "job_level": reading.level,
        "industries": sorted(_industries(combined)),
        "work_mode": _checked_work_mode(jd_text, combined),
        "licenses": licenses,
        "clearance_required": clearance_required,
        "work_authorization_restricted": bool(_WORKAUTH_JD.search(combined))
        or jd["sponsorship"]["status"] == jd_profile.SPONSORSHIP_NOT_OFFERED,
        "text_length": len(blob),
        "jd": jd,
    }


def extract_requirements(jd_text: Any, title: Any = "") -> Dict[str, Any]:
    """Deterministic requirement profile for one posting.

    Cached in-process by (jd_text, title). This is also the exact unit an
    asynchronous, once-per-changed-JD extraction job would persist under
    `content_hash`; the request path never depends on that job existing.
    """
    return dict(_extract_requirements_cached(str(jd_text or ""), str(title or "")))


# Keys `score()` reads off a requirement profile. A stored profile missing any
# of these is treated as unusable rather than silently scored with defaults,
# because a partial profile scores HIGH (absent requirements award the neutral
# 60% credit) and would quietly promote junk to the top of a guest's results.
_REQUIRED_PROFILE_KEYS = (
    "required_skills", "preferred_skills", "required_years",
    "required_degree_level", "role_family", "job_level", "industries",
    "work_mode", "licenses", "clearance_required",
    "work_authorization_restricted",
)


# Skills that almost every posting names and that therefore discriminate
# between candidates barely at all. They are still SCORED (a posting that wants
# stakeholder management and the resume shows it is a real, if weak, signal) —
# they just cannot be the ONLY thing a posting published, because then there is
# no measurable technical requirement to assess a fit against.
#
# Measured: 5,588 of 30,000 active postings (18%) name nothing but these.
_GENERIC_SKILLS = frozenset({
    "communication", "teamwork", "collaboration", "interpersonal",
    "leadership", "problem solving", "critical thinking", "time management",
    "organization", "attention to detail", "multitasking", "adaptability",
    "work ethic", "self motivated", "documentation", "writing",
    "presentation", "public speaking", "training", "mentoring", "onboarding",
    "recruiting", "scheduling", "planning", "budgeting", "negotiation",
    "customer service", "compliance", "reporting", "research", "analysis",
    "data entry", "excel", "microsoft office", "word", "powerpoint",
    "outlook", "google workspace", "project management",
    "stakeholder management", "account management", "lead generation", "crm",
})

# How much measurable evidence a posting must publish. Set from the live
# inventory rather than by feel: the real technical families publish a MEDIAN
# of 8-13 skills (devops 11, software_engineering 9, data_engineering 13,
# security 8, qa 8), while 4,703 postings (15.6%) name two or fewer.
#
# The bar is on DISCRIMINATING skills, not raw count, because both failure
# modes are real:
#   * "Corrosion Reliability Engineer" published ["teamwork", "monitoring"];
#     the resume matched "monitoring" and one-of-two read as 50% requirement
#     coverage -> 15 of 30 points -> a final 75, "good match", ranked above
#     genuine SRE roles. One incidental word in common is not half a job.
#   * "Requirements: Kubernetes and Terraform." is only two skills but both
#     are hard and specific, and that posting is perfectly measurable.
# So: two hard skills is enough, and a longer list still needs at least one.
_MIN_HARD_SKILLS = 2
_MIN_TOTAL_SKILLS = 3


def _hard_skills(names: Sequence[str]) -> List[str]:
    """The named skills that actually discriminate (see `_GENERIC_SKILLS`)."""
    return [s for s in names if str(s).strip().lower() not in _GENERIC_SKILLS]


def has_job_requirements(reqs: Any) -> bool:
    """Did this posting publish anything the scorer can actually measure?

    Public because the retrieval path uses the SAME predicate to decide what a
    guest is allowed to see (ADR-001's rule: fewer true matches beat more
    manufactured ones). Keeping one definition means the scorer's cap and the
    feed's exclusion can never disagree about what "no evidence" means.

    Failing this does NOT hide the posting from the scorer — it routes to the
    `insufficient_job_requirements` hard constraint, which caps the score at 45
    and says so in the explanation ("this posting does not publish readable
    requirements"). The row is still shown, honestly labelled.
    """
    if not isinstance(reqs, dict):
        return False
    if reqs.get("requirements_source") in (None, "", "none"):
        return False
    named = list(reqs.get("required_skills") or []) + \
        list(reqs.get("preferred_skills") or [])
    hard = _hard_skills(named)
    if len(hard) >= _MIN_HARD_SKILLS:
        return True
    return len(named) >= _MIN_TOTAL_SKILLS and len(hard) >= 1


def _precomputed_requirements(stored: Any) -> Optional[Dict[str, Any]]:
    """Validate a requirement profile persisted by the ingestion path.

    Returns the profile only when it is complete AND was produced by a scorer
    version whose EXTRACTION contract matches this one
    (`_COMPATIBLE_REQUIREMENT_VERSIONS`). Returns None otherwise, which makes
    the caller fall back to extracting from the JD body - correct, just slower,
    and on an inventory row (whose body lives in S3) not possible at all.

    This is the backward-compatibility half of the 2.0 -> 2.1 migration: the
    weights changed, the extracted fields did not, so 216,687 stored profiles
    stay valid and no posting becomes unscorable at deploy time.
    """
    if not isinstance(stored, dict) or not stored:
        return None
    if stored.get("score_version") not in _COMPATIBLE_REQUIREMENT_VERSIONS:
        return None
    if any(k not in stored for k in _REQUIRED_PROFILE_KEYS):
        return None
    # Repair old inventory in memory while the stored JD refresh catches up.
    # Requirements may be shared by multiple scorers, so never mutate them.
    for field in ("required_skills", "preferred_skills"):
        skills = stored.get(field) or []
        if any(s in LEGACY_SKILL_NAMES for s in skills):
            restored = list(dict.fromkeys(canonical_stored_skill(s) for s in skills))
            stored = {**stored, field: restored}
    return stored


# ---------------------------------------------------------------------------
# Resume profile
# ---------------------------------------------------------------------------

def _resume_skill_items(resume: Dict[str, Any]) -> List[str]:
    """The resume's skill list as separate items (grouped or flat)."""
    skills = (resume or {}).get("skills")
    items: List[str] = []
    if isinstance(skills, dict):
        for group in skills.values():
            if isinstance(group, (list, tuple)):
                items.extend(str(x) for x in group)
            elif group:
                items.extend(p for p in re.split(r"[,;|]", str(group)) if p.strip())
    elif isinstance(skills, (list, tuple)):
        for x in skills:
            if isinstance(x, dict):
                items.append(str(x.get("name") or x.get("skill") or ""))
            else:
                items.append(str(x))
    elif skills:
        items.extend(p for p in re.split(r"[,;|]", str(skills)) if p.strip())
    return [i for i in items if i.strip()]


def _resume_text_parts(resume: Dict[str, Any]) -> Tuple[str, str]:
    """(experience_text, listed_skills_text).

    Experience text is work bullets, titles, companies, project bullets and
    project tech. Evidence found there is real applied evidence; evidence
    found only in the skills block is a claim. They are weighted differently.
    """
    exp_bits: List[str] = []
    for entry in (resume.get("experience") or []):
        if not isinstance(entry, dict):
            continue
        exp_bits.append(str(entry.get("title") or ""))
        exp_bits.append(str(entry.get("company") or ""))
        for b in (entry.get("bullets") or []):
            exp_bits.append(str(b))
    for proj in (resume.get("projects") or []):
        if not isinstance(proj, dict):
            continue
        exp_bits.append(str(proj.get("name") or ""))
        exp_bits.append(str(proj.get("tech") or ""))
        for b in (proj.get("bullets") or []):
            exp_bits.append(str(b))
    skills_bits: List[str] = []
    skills = resume.get("skills")
    if isinstance(skills, dict):
        for group in skills.values():
            if isinstance(group, (list, tuple)):
                skills_bits.extend(str(s) for s in group)
            elif group:
                skills_bits.append(str(group))
    elif isinstance(skills, (list, tuple)):
        skills_bits.extend(str(s) for s in skills)
    skills_bits.extend(str(c) for c in (resume.get("certifications") or []))
    return "\n".join(exp_bits), "\n".join(skills_bits)


def _resume_months(resume: Dict[str, Any]) -> Optional[int]:
    """Total MONTHS of dated experience, or None when nothing is dated.

    Months, not years, is the honest unit for the early-career résumés this
    engine gets most of. `_resume_years` floors to whole years, so five months
    of internships and zero months of anything both read `0` - the two
    candidates then scored identically against every posting, and a résumé
    WITH dated evidence scored WORSE than one with none (a `None` falls
    through to the seniority-band branch of `_score_experience`, which is
    kinder than a zero-year gap). `has_dated_experience: True` beside
    `years: 0` was the visible symptom of that.

    Internship and co-op months COUNT, at full calendar weight. A dated,
    supervised, paid engagement is professional experience; the thing that
    makes it junior is its LENGTH and the seniority band the title carries,
    and both of those are already modelled. Discounting it a second time here
    would be pricing the same fact twice.
    """
    explicit = resume.get("experience_months")
    if explicit is not None:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    explicit_years = resume.get("experience_years")
    if explicit_years is not None:
        try:
            return max(0, int(explicit_years)) * 12
        except (TypeError, ValueError):
            pass
    entries = resume.get("experience") or []
    if not any(str((e or {}).get("dates") or "").strip()
               for e in entries if isinstance(e, dict)):
        return None
    try:
        from services.resume_parser import ResumeParser
        months = ResumeParser._experience_intervals_months(resume)
    except Exception:  # pragma: no cover - parser import is optional here
        return None
    return max(0, int(months or 0))


def _resume_years(resume: Dict[str, Any]) -> Optional[int]:
    """Total WHOLE years from DATED evidence only. No dates means None
    (unknown), never a guess: inventing a duration is a resume fact the
    candidate did not state.

    Still the floor, deliberately: five months is not one year and this number
    is displayed. The sub-year detail lives in `_resume_months`, which is what
    `_score_experience` actually compares.
    """
    months = _resume_months(resume)
    if months is None:
        return None
    return months // 12


def build_resume_profile(resume: Dict[str, Any],
                         target_roles: Sequence[Any] = ()) -> Dict[str, Any]:
    """Everything the scorer needs from one parsed resume, computed once and
    reused across every posting in a batch.

    `target_roles` is the caller's DECLARED targets from onboarding
    (`user_preferences.target_roles`). Nothing in the scoring path read them
    before 2.2 - six canonical titles a user typed into onboarding were
    visible to career_paths, differentiation, trend_signal and career_readiness
    and invisible to the one number the feed ranks on. They are passed to
    `tech_taxonomy.classify_resume`, which fences them: see that function's
    docstring for the precedence (titles > tools > declared targets) and for
    why a declared target can never make somebody INELIGIBLE for anything.

    They also fall back to `resume["target_roles"]`, so a caller holding the
    preferences document can supply them without threading a second argument.
    """
    resume = resume or {}
    if not target_roles:
        target_roles = resume.get("target_roles") or ()
    exp_text, skills_text = _resume_text_parts(resume)
    full = "\n".join([
        str(resume.get("summary") or ""), exp_text, skills_text,
        str(((resume.get("contact") or {}).get("location")) or ""),
        "\n".join(str((e or {}).get("degree") or "") + " " + str((e or {}).get("institution") or "")
                  for e in (resume.get("education") or []) if isinstance(e, dict)),
    ])
    titles = [str((e or {}).get("title") or "") for e in (resume.get("experience") or [])
              if isinstance(e, dict)]
    families = {f for f in (classify_role(t) for t in titles) if f}
    # Only when no title yielded a family, and each source only when every one
    # before it yielded nothing: the summary, then the roles the user declared,
    # then the degree. Never a default family.
    #
    # The later two exist because titles held while studying often name no
    # discipline at all ("Graduate Research Assistant", "Intern"). A power-
    # systems graduate's resume classified as nothing, and a resume with no
    # family retrieves the WHOLE market, so they were shown software,
    # nursing and billing roles above every electrical one we held.
    degrees = [str((e or {}).get("degree") or "") + " "
               + str((e or {}).get("field_of_study") or (e or {}).get("major") or "")
               for e in (resume.get("education") or []) if isinstance(e, dict)]
    for fallback in ([resume.get("summary") or ""], list(target_roles or ()), degrees):
        if families:
            break
        families = {f for f in (classify_role(t) for t in fallback) if f}
    listed = set(find_skills(skills_text)) | resume_item_skills(_resume_skill_items(resume))
    applied = set(find_skills(exp_text))
    # Computed once: `level` reads it too, so a second `_resume_years` call
    # here could silently disagree with the `years` the profile reports.
    _months = _resume_months(resume)
    _years = None if _months is None else _months // 12
    return {
        "experience_skills": applied,
        "listed_skills": listed,
        "skills_only": not any(resume.get(k) for k in (
            "experience", "projects", "education", "certifications", "summary")),
        "all_text": _norm(full + "\n" + "\n".join(degrees)),
        "titles": [t for t in titles if t.strip()],
        "families": families,
        # Specialties the titles held and the degrees name. Read only inside
        # a shared legacy family (`_specialty_tier`).
        "legacy_specialties": legacy_specialties(titles + degrees),
        # The CANONICAL occupation classification, on the same 14/101 tree the
        # postings are classified with. `families` above is the legacy 32-key
        # reading, kept because `job_postings.role_family` is written from it.
        # Alignment scores against THIS.
        "tech": _resume_taxonomy(titles, sorted(listed | applied),
                                 resume.get("summary") or "", exp_text,
                                 target_roles),
        "years": _years,
        # Months as well as years. `years` is floored and is what the product
        # SHOWS; `experience_months` is what `_score_experience` compares, so
        # eleven months of dated work is no longer indistinguishable from
        # never having worked. See `_resume_months`.
        "experience_months": _months,
        # Years as well as titles: an early-career resume whose only
        # band-bearing titles are internships used to resolve to `intern` no
        # matter how much dated experience sat beside it. See `resume_level`.
        "level": resume_level(titles, _years),
        "degree_level": _degree_level(_norm(" ".join(
            str((e or {}).get("degree") or "") for e in (resume.get("education") or [])
            if isinstance(e, dict)))),
        # Employment evidence only - NOT projects, education or the summary.
        # See `_resume_industries` for the live résumé this was measured on.
        "industries": _resume_industries(resume),
        "location": _norm((resume.get("contact") or {}).get("location") or ""),
        "has_dated_experience": _months is not None,
        "declared_target_roles": [str(t) for t in (target_roles or ()) if str(t or "").strip()],
    }


#: Persisted onto résumé profiles so a stored profile can be read back
#: without re-classifying, and so a taxonomy upgrade is detectable.
RESUME_TAXONOMY_KEYS = ("role_families", "role_specialties", "taxonomy_version",
                        "tech_scope", "non_tech_domain",
                        "classification_confidence")


def _resume_taxonomy(titles: Sequence[Any], skills: Sequence[Any],
                     summary: Any = "", exp_text: Any = "",
                     target_roles: Sequence[Any] = ()) -> Dict[str, Any]:
    """The résumé's own families/specialties on the canonical tree.

    Degrades to an empty, `unknown`-scoped result on any failure: a taxonomy
    problem must cost a candidate their role points, never their whole score.
    """
    try:
        from services import tech_taxonomy as tx
        return tx.classify_resume(titles=titles, skills=skills,
                                  summary=summary, descriptions=[exp_text],
                                  target_roles=target_roles)
    except Exception as exc:  # pragma: no cover - never break scoring
        logger.debug("fit_score._resume_taxonomy: %s", exc)
        return {"role_families": [], "role_specialties": [],
                "taxonomy_version": "error", "tech_scope": "unknown",
                "non_tech_domain": None, "classification_confidence": 0.0}


@lru_cache(maxsize=12288)
def _inventory_occupation(title, skills, specialty):
    """Only the occupation fields of a public, bodyless inventory posting.

    These are the inputs classify uses for the occupation. Years, seniority,
    profile evidence, eligibility and the final score are never cached here.
    """
    from services import tech_taxonomy as tx
    got = tx.classify(title, skills=skills, requirements={"engineering_specialty": specialty},
                      _occupation_only=True)
    return tuple(got.role_families), tuple(got.role_specialties), got.tech_scope, got.taxonomy_version


def job_taxonomy(job: Optional[Dict[str, Any]], reqs: Dict[str, Any],
                 job_title: str = "") -> Dict[str, Any]:
    """The job's families/specialties, preferring the value stored at ingest.

    `job_postings.tech` is written by `job_inventory_service.normalize_posting`
    from the FULL body, which the request path no longer has (it lives in S3).
    Re-deriving from the title alone would throw away the better answer, so the
    stored subdocument wins whenever it is present and current.
    """
    stored = (job or {}).get("tech")
    if (not reqs.get("engineering_specialty") and isinstance(stored, dict)
            and stored.get("role_families") and not INTEGRATION_ARCHITECT.search(_norm(job_title))):
        return {"role_families": list(stored.get("role_families") or []),
                "role_specialties": list(stored.get("role_specialties") or []),
                "tech_scope": stored.get("tech_scope") or "unknown",
                "taxonomy_version": stored.get("taxonomy_version") or "",
                "source": "stored"}
    try:
        from services import tech_taxonomy as tx
        posting = job or {}
        title = job_title or posting.get("title") or ""
        description = str(posting.get("description") or posting.get("jd_text") or "")[:8000]
        skills = (reqs.get("required_skills") or []) + (reqs.get("preferred_skills") or [])
        specialty = reqs.get("engineering_specialty") or ""
        if (posting.get("_inventory") and not description and isinstance(title, str)
                and len(title) <= 240 and isinstance(specialty, str) and len(specialty) <= 60
                and len(skills) <= 48 and all(isinstance(s, str) and len(s) <= 80 for s in skills)):
            families, specialties, scope, version = _inventory_occupation(title, tuple(skills), specialty)
            return {"role_families": list(families), "role_specialties": list(specialties),
                    "tech_scope": scope, "taxonomy_version": version, "source": "derived"}
        got = tx.classify(title, description=description, skills=skills, requirements=reqs)
        return {"role_families": list(got.role_families),
                "role_specialties": list(got.role_specialties),
                "tech_scope": got.tech_scope,
                "taxonomy_version": got.taxonomy_version,
                "source": "derived"}
    except Exception as exc:  # pragma: no cover
        logger.debug("fit_score.job_taxonomy: %s", exc)
        return {"role_families": [], "role_specialties": [],
                "tech_scope": "unknown", "taxonomy_version": "error",
                "source": "error"}


def resume_level(titles: Sequence[Any],
                 years: Any = None) -> Optional[str]:
    """The HIGHEST band the resume supports, from titles AND years, or None.

    Not "the first title that states one". That was order-dependent in a way
    that quietly mis-levels people: a resume listing
    ["Cloud/DevOps Engineer", "Associate Software Developer Intern", ...]
    resolves its first title to None and its second to `intern`, so a
    candidate with two years and a Master's was scored as an intern - and
    `_score_experience` then capped their points on the ENTRY roles they were
    actually applying to, because entry is one band above intern.

    Taking the maximum is the honest read: an internship on a resume is
    something a person has ALSO done, never a ceiling on what they are. It is
    also the conservative direction for the over-qualification branch, which is
    the only place a higher band costs a candidate points.

    YEARS ARE THE SECOND SIGNAL, for the same reason. Taking the max over
    titles alone still lands on `intern` whenever the only band-BEARING titles
    are internships - which is the normal shape of an early-career resume,
    because "Software Engineer, Contract" and "Cloud and DevOps Engineer"
    state no band at all and return None. A live account with three years of
    production experience across five such titles resolved to `intern`, and
    `_score_experience` then ranked SDE-Intern reqs (77) above SDE-III (40).

    The years reading is the same ladder `level_from_signals` already applies
    to a POSTING's stated requirement (`_YEARS_TO_LEVEL`), so the two sides of
    the comparison are finally derived the same way. It can only ever RAISE
    the verdict: a title that states `senior` outranks two years of dated
    experience, because the title is the person's own claim and the years may
    simply be undated on the page.
    """
    best: Optional[str] = None
    for title in titles or []:
        level = title_level(title)
        if level is None:
            continue
        if best is None or _LEVEL_ORDER.get(level, -1) > _LEVEL_ORDER.get(best, -1):
            best = level

    from_years = _level_from_years(years)
    # Years cannot carry a resume past entry when every role on it was held
    # as a student or trainee. See `early_career_only`.
    if from_years is not None and early_career_only(titles) \
            and _LEVEL_ORDER.get(from_years, -1) > _LEVEL_ORDER.get("entry", -1):
        from_years = "entry"
    if from_years is not None and (
            best is None
            or _LEVEL_ORDER.get(from_years, -1) > _LEVEL_ORDER.get(best, -1)):
        best = from_years
    return best


def _level_from_years(years: Any) -> Optional[str]:
    """The band a count of years supports, on `_YEARS_TO_LEVEL`, or None.

    Shared with `level_from_signals` so a candidate's three years and a
    posting's "3+ years" resolve to the same word. `None`/unparseable/negative
    is unknown, never zero - not stating a number is not the same as stating
    none, the rule this module applies to every other absent signal.
    """
    if years is None:
        return None
    try:
        n = int(years)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    for ceiling, level in _YEARS_TO_LEVEL:
        if n <= ceiling:
            return level
    return "staff"


def _profile_from_skills(resume_skills: Sequence[str],
                         titles: Optional[Sequence[str]] = None,
                         years: Optional[int] = None) -> Dict[str, Any]:
    """Degraded profile for callers that only have a skill list (the feed
    pipelines). Every skill counts as a LISTED claim, never as applied
    experience, so a skills-only caller can never out-score a real resume."""
    canon: Set[str] = resume_item_skills(resume_skills or [])
    title_list = [str(t) for t in (titles or []) if str(t or "").strip()]
    return {
        "experience_skills": set(),
        "listed_skills": canon,
        "skills_only": True,
        "all_text": _norm("\n".join(list(resume_skills or []) + title_list)),
        "titles": title_list,
        "families": {f for f in (classify_role(t) for t in title_list) if f},
        # 2.2: this path had NO `tech` key at all, so `_score_role` read an
        # empty taxonomy and every skills-only caller got `role_alignment:
        # unknown` on every posting - the same 25-point blind spot the résumé
        # path had, in the pipeline that feeds the guest and inventory flows.
        "tech": _resume_taxonomy(title_list, sorted(canon)),
        "years": years,
        "experience_months": None if years is None else int(years) * 12,
        "level": resume_level(title_list, years),
        "degree_level": 0,
        "industries": set(),
        "location": "",
        "has_dated_experience": years is not None,
        "declared_target_roles": [],
    }


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------

_LEVEL_WORDS = re.compile(
    r"(?<![a-z])(senior|sr\.?|junior|jr\.?|staff|principal|lead|entry level|entry-level|"
    r"associate|intern|i{1,3}|iv|v)(?![a-z])")
_TITLE_STOP = {"of", "the", "and", "for", "a", "an", "to", "in", "at", "with"}


def _title_tokens(title: str) -> Set[str]:
    t = _LEVEL_WORDS.sub(" ", _norm(title))
    return {w for w in re.findall(r"[a-z][a-z+#.]{2,}", t) if w not in _TITLE_STOP}


def effective_role_family(reqs: Dict[str, Any], job_title: Any) -> Optional[str]:
    """The role family actually used to score, given the posting and its title.

    A STORED `role_family` is not taken at face value, for two reasons:

    1. The TITLE outranks it. `extract_requirements` falls back to classifying
       off the JD BODY when the title yields nothing, and a body is full of
       incidental engineering vocabulary — "Temporary Research Assistant" at
       the University of Chicago is stored as `software_engineering` on that
       basis and was collecting 23 of 25 role-alignment points in a cloud
       engineer's feed. A title that classifies is direct evidence about the
       role; a body that merely mentions software is not. When the title says
       nothing and the only claim is body-derived, the family is treated as
       UNDETERMINED, which is the honest reading.

    2. A profile written before the physical-qualifier veto (see
       EXTRACTOR_VERSION v3) still carries the old family, so the veto is
       re-applied live rather than waiting for every shard to be re-crawled.

    Public because `score` reports it in the `evidence` block: the family named
    in the explanation must be the one the score was actually computed from.
    """
    job_fam = (reqs or {}).get("role_family")
    if job_fam in {"software_engineering", "hardware_engineering"} and reqs.get("engineering_specialty"):
        return job_fam
    title_fam = classify_role(job_title)
    if title_fam:
        job_fam = title_fam
    elif job_fam in _SOFTWARE_FAMILIES:
        job_fam = None
    if job_fam in _SOFTWARE_FAMILIES and _PHYSICAL_QUALIFIER_RE.search(_norm(job_title)):
        return "hardware_engineering"
    return job_fam


# None is a real result for an unclassified posting.
_FAMILY_UNSET = object()


def _score_role(reqs: Dict[str, Any], prof: Dict[str, Any], job_title: str,
                job_tax: Optional[Dict[str, Any]] = None, *, job_family=_FAMILY_UNSET
                ) -> Tuple[float, str, bool, Dict[str, Any]]:
    """(points, detail, unrelated_flag, alignment)

    Scored on the canonical 14/101 tree via
    `tech_taxonomy.role_alignment`, which distinguishes

        exact_specialty > adjacent_specialty > same_family >
        adjacent_family > unrelated

    where the previous implementation's finest software distinction was the
    single family `software_engineering`. That flatness is the mechanical
    reason a user saw only a handful of jobs above 80: for anyone in software,
    this 25-point component was very nearly a constant, so ranking collapsed
    onto skill overlap and the whole distribution compressed.

    A title-token overlap bonus is retained as a TIE-BREAK inside a tier, not
    as a tier of its own - "Engineer" appearing on both sides is weak evidence
    and it used to be able to outrank a real specialty match.
    """
    mx = COMPONENT_MAX["role_alignment"]
    tax = job_tax or {}
    res_tax = prof.get("tech") or {}

    try:
        from services import tech_taxonomy as tx
        align = tx.role_alignment(
            job_families=tax.get("role_families") or [],
            job_specialties=tax.get("role_specialties") or [],
            resume_families=res_tax.get("role_families") or [],
            resume_specialties=res_tax.get("role_specialties") or [],
            job_scope=tax.get("tech_scope"),
            resume_scope=res_tax.get("tech_scope"),
            resume_non_tech_domain=res_tax.get("non_tech_domain"),
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("fit_score._score_role: %s", exc)
        align = {"tier": "unknown", "weight": 0.6, "detail": "",
                 "cross_domain": False, "matched": None}

    tier = str(align.get("tier") or "unknown")
    weight = float(align.get("weight") or 0.6)

    # Legacy fallback. The canonical tree returns `unknown` when either side
    # carries no taxonomy signal, and "unknown" must never be scored as
    # "unrelated" — but the 32-key legacy classification sometimes DOES know
    # both sides (it reads "Registered Nurse" and "Staff Accountant", which
    # `tech_taxonomy` deliberately declines to give a tech family). Where the
    # legacy reading is confident on both sides and says the two are
    # unrelated, that is real evidence and it is used. Taxonomy leads; legacy
    # only speaks when taxonomy is silent.
    if tier == "unknown":
        legacy = _legacy_role_tier(reqs, prof, job_title, job_family=job_family)
        if legacy is not None:
            tier, weight, legacy_detail = legacy
            align = dict(align)
            align["tier"] = tier
            align["weight"] = weight
            align["detail"] = legacy_detail
            align["source"] = "legacy_families"
            align["cross_domain"] = tier == "unrelated"

    # A weak taxonomy must not turn generic administrative overlap into
    # strong occupational evidence. Require a positive signal on BOTH sides.
    if tier == "unknown" and prof.get("families"):
        family = effective_role_family(reqs, job_title) if job_family is _FAMILY_UNSET else job_family
        technical = {"software_engineering", "devops", "data_engineering", "data_science",
                     "security", "qa"}
        other = {"medical_coding", "accounting", "legal", "sales", "retail", "nursing", "allied_health",
                 "social_work", "admin", "customer_support", "hr", "marketing"}
        candidate = set(prof["families"])
        conflict = ((family in other and candidate <= technical) or
                    (family in technical and candidate <= other))
        if conflict and not (RELATED_FAMILIES.get(family, set()) & candidate):
            tier, weight = "unrelated", 0.08
            align = dict(align, tier=tier, weight=weight, cross_domain=True,
                         source="occupation_conflict",
                         detail="The posting and your background describe different occupations.")

    # Skills can support a positive match when there is no title. They
    # cannot establish employment history or make another job ineligible.
    if tier == "unknown" and not prof.get("families") and classify_role(job_title) == "sales":
        skills = (prof.get("listed_skills") or set()) | (prof.get("experience_skills") or set())
        signals = skills & {"crm", "account management", "lead generation", "sales strategy",
                            "sales calls", "sales pipeline", "territory management", "upselling"}
        if len(signals) >= 2 and signals - {"crm", "account management"}:
            tier, weight = "same_family", 0.65
            align = dict(align, tier=tier, weight=weight, source="skills", cross_domain=False,
                         detail=f"Sales skills listed include {_humanize(sorted(signals))}.")

    # Role LEVEL, not role family. "Field Service Technician, Electrical
    # Controls" is in an electrical engineer's family and specialty, so both
    # classifiers call it a specialty match - and it was #1 on a live
    # electrical-power graduate's board at 80, above "Electrical Engineer 1".
    # IT-support desks reached the same board the same way. A technician,
    # trade or support-desk job is a different job from the professional role
    # the résumé holds, so for a résumé that is engineering-level and has never
    # held such a title, the match is capped at the adjacent rung. It is still
    # shown and still eligible: this is ordering evidence, not a verdict.
    if (tier in _ROLE_LEVEL_CAPPED_TIERS
            and _TECHNICIAN_TITLE.search(_norm(job_title))
            and _engineering_level_resume(prof)):
        tier = "adjacent_family"
        weight = min(weight, 0.46)
        align = dict(align)
        align["tier"] = tier
        align["weight"] = weight
        align["detail"] = ("A technician or support role; your background is "
                           "engineering-level work.")
        align["source"] = "role_level"

    # Customer-facing implementation can require production engineering.
    # A title alone, product demos or a skills list cannot establish it.
    if (tier == "unrelated" and not align.get("cross_domain")
            and re.search(r"\b(?:forward deployed|(?:software|ai) solutions?) engineer\b", _norm(job_title))
            and not re.search(r"\b(?:sales|gtm|revops|advertising|ads)\b", _norm(job_title))
            and set(prof.get("families") or ()) & {"software_engineering", "devops", "data_engineering"}):
        implementation = {"python", "java", "typescript", "javascript", "go", "c#", "c++",
                          "node.js", "react", "sql", "rest api", "ci/cd", "microservices",
                          "distributed systems", "kubernetes", "docker", "terraform"}
        common = implementation.intersection(reqs.get("required_skills") or ())
        applied = common.intersection(prof.get("experience_skills") or ())
        if len(applied) >= 2 and len(common) >= 3:
            tier, weight = "adjacent_specialty", 0.78
            align = dict(align, tier=tier, weight=weight, matched=None,
                         source="implementation_skills",
                         detail="Customer-facing engineering uses your hands-on work in "
                                + ", ".join(sorted(applied)[:3]) + ".")

    # Tie-break, capped so it can never promote a tier.
    job_tokens = _title_tokens(job_title)
    res_tokens: Set[str] = set()
    for t in prof.get("titles") or []:
        res_tokens |= _title_tokens(t)
    overlap = job_tokens & res_tokens
    if overlap and tier not in ("unrelated", "exact_specialty"):
        weight = min(weight + 0.04 * min(len(overlap), 2),
                     _TIER_CEILING.get(tier, weight))

    detail = str(align.get("detail") or "")
    if tier == "unknown":
        detail = detail or "Role family could not be determined from either side."
    elif tier == "exact_specialty":
        detail = ("Your resume shows general software engineering work."
                  if align.get("matched") == "general_software"
                  else f"Same specialty as your background: {align.get('matched')}.")
    align = dict(align)
    align["overlap_tokens"] = sorted(overlap)[:6]
    align["effective_weight"] = round(weight, 3)
    return mx * weight, detail, tier == "unrelated", align


#: Job titles that name technician, trade or support-desk work. Bare "tech" is
#: deliberately absent - "Tech Lead" is an engineering title.
_TECHNICIAN_TITLE = re.compile(
    r"(?<![a-z])(technicians?|installers?|electricians?|linem[ae]n|lineworkers?|"
    r"line workers?|apprentices?|mechanics?|assemblers?|wiremen|wireman|"
    r"help ?desk|desktop support|service desk|it support|technical support)"
    r"(?![a-z])")
#: Engineering-level work in a held or declared title.
_ENGINEERING_LEVEL_TITLE = re.compile(
    r"(?<![a-z])(engineer|engineering|scientist|developer|architect|designer)(?![a-z])")
_ROLE_LEVEL_CAPPED_TIERS = frozenset(
    {"exact_specialty", "adjacent_specialty", "same_family", "unknown"})


def _engineering_level_resume(prof: Dict[str, Any]) -> bool:
    """Engineering-level background that has never held a technician title.

    Engineering-level means an engineering title held or declared, or a
    bachelor's degree or higher next to an engineering specialty the degrees
    name (`legacy_specialties`) - a power-systems graduate whose titles were
    assistantships qualifies through her degree. A résumé that HAS held a
    technician title never qualifies: for them a technician role is their own
    work."""
    titles = [_norm(t) for t in (prof.get("titles") or [])]
    if any(_TECHNICIAN_TITLE.search(t) for t in titles):
        return False
    declared = [_norm(t) for t in (prof.get("declared_target_roles") or [])]
    if any(_ENGINEERING_LEVEL_TITLE.search(t) and not _TECHNICIAN_TITLE.search(t)
           for t in titles + declared):
        return True
    return int(prof.get("degree_level") or 0) >= 2 and bool(prof.get("legacy_specialties"))


#: Specialties inside a coarse legacy family.
#:
#: `hardware_engineering` holds electrical, mechanical, civil, chemical and
#: aerospace engineering together, and `hr` holds HR systems, recruiting,
#: total rewards and generalist work, so every one of them scored
#: `same_family` against every other - the flatness `tech_taxonomy`'s
#: specialties removed for software. Measured on live boards: a power-systems
#: graduate saw "Mechanical Engineer" at 72 and 77 above "Electrical Design
#: Engineer - Electric Power" at 62 (rank 64), and a Workday HCM analyst saw
#: eleven "HR Generalist" postings above "Senior HRIS Analyst".
#:
#: Electrical leaves out "transmission" and "distribution": a gearbox and a
#: warehouse use both words.
_LEGACY_SPECIALTIES: Dict[str, Tuple[Tuple[str, re.Pattern], ...]] = {
    "hardware_engineering": (
        ("electrical", re.compile(
            r"(?<![a-z])(electrical|electronics?|electric power|power systems?|"
            r"power engineer\w*|substation|protection (and|&) control|relay|"
            r"switchgear|high voltage|mechatronic\w*)(?![a-z])")),
        ("mechanical", re.compile(
            r"(?<![a-z])(mechanical|hvac|thermal|mechatronic\w*)(?![a-z])")),
        ("civil", re.compile(r"(?<![a-z])(civil|structural|geotechnical)(?![a-z])")),
        ("chemical", re.compile(r"(?<![a-z])chemical(?![a-z])")),
        ("aerospace", re.compile(r"(?<![a-z])(aerospace|propulsion|avionics)(?![a-z])")),
        ("manufacturing", re.compile(
            r"(?<![a-z])(manufacturing|industrial|supplier development|supplier quality)(?![a-z])")),
        ("materials", re.compile(r"(?<![a-z])(materials|metallurg\w*)(?![a-z])")),
    ),
    "hr": (
        ("hr systems", re.compile(HR_PLATFORM + r"|\b(?:ultipro|people analytics|hr data)\b")),
        ("recruiting", re.compile(
            r"(?<![a-z])(recruit\w*|talent acquisition|sourcer|sourcing)(?![a-z])")),
        ("total rewards", re.compile(
            r"(?<![a-z])(compensation|benefits|total rewards|payroll)(?![a-z])")),
        ("hr generalist", re.compile(
            r"(?<![a-z])(hr generalist|human resources generalist|hr business partner|"
            r"hrbp|hr partner|people partner|employee relations|hr advisor|"
            r"hr consultant)(?![a-z])")),
    ),
}


def legacy_specialties(texts: Iterable[Any]) -> Set[str]:
    """Every legacy-family specialty the texts name. Names are unique across
    families, so one set serves every family."""
    found: Set[str] = set()
    for text in texts or []:
        blob = _norm(text)
        if not blob.strip():
            continue
        if _power_engineering_title(blob):
            found.add("electrical")
        # An employer or division suffix such as "… Power Engineering"
        # is not evidence against an explicit structural or civil role.
        if re.search(r"\b(?:civil|structural|geotechnical|mechanical) engineer", blob):
            blob = re.sub(r"\bpower engineering\b", "", blob)
        for specialties in _LEGACY_SPECIALTIES.values():
            for name, pattern in specialties:
                if pattern.search(blob):
                    found.add(name)
    return found


def _specialty_tier(job_fam: str, job_title: str,
                    prof: Dict[str, Any]) -> Optional[Tuple[str, float, str]]:
    """Specialty match inside one legacy family, or None when either side
    names no specialty of that family (which keeps `same_family`)."""
    names = {name for name, _ in _LEGACY_SPECIALTIES.get(job_fam, ())}
    mine = (prof.get("legacy_specialties") or set()) & names
    theirs = legacy_specialties([job_title]) & names
    if not mine or not theirs:
        return None
    shared = sorted(mine & theirs)
    if shared:
        return ("adjacent_specialty", 0.84,
                f"Same specialty as your background - {shared[0]}.")
    return ("adjacent_family", 0.46,
            f"A different specialty from your background "
            f"({_humanize(sorted(theirs))}, not {_humanize(sorted(mine))}).")


def _legacy_role_tier(reqs: Dict[str, Any], prof: Dict[str, Any],
                      job_title: str, *, job_family=_FAMILY_UNSET) -> Optional[Tuple[str, float, str]]:
    """`(tier, weight, detail)` from the 32-key legacy families, or None.

    Returns None unless BOTH sides classify — an absent legacy family is the
    same non-answer as an absent taxonomy family, and turning it into
    "unrelated" is exactly the mistake this whole module is correcting.
    """
    job_fam = effective_role_family(reqs, job_title) if job_family is _FAMILY_UNSET else job_family
    fams = prof.get("families") or set()
    if not job_fam or not fams:
        return None
    if job_fam in fams:
        # A family only the BODY supplied earns partial credit, not a match.
        # "Floral Department Manager" is stored `hr` because its posting
        # mentions human resources, and was collecting same-family credit in
        # an HRIS analyst's feed. Not None: an unknown component is EXCLUDED
        # from the average (`_normalized_score`), which scores these rows
        # HIGHER than a title-confirmed match - measured, it lifted
        # "Engineering Technician I" from 77 to 83 on an electrical board.
        if classify_role(job_title) is None:
            return ("adjacent_family", 0.46,
                    "This posting's title names no role; its description reads "
                    "as your field.")
        specialty = _specialty_tier(job_fam, job_title, prof)
        if specialty is not None:
            return specialty
        return ("same_family", 0.70,
                "Your background is in the same role family as this posting.")
    if RELATED_FAMILIES.get(job_fam, set()) & fams:
        return ("adjacent_family", 0.46,
                "Your background is in an adjacent role family.")
    # `unrelated` is the harshest verdict this function can return (0.08), and
    # the 32-key legacy tree is the COARSER of the two classifiers. When the
    # canonical taxonomy declined to classify the resume at all — no families,
    # no specialties, confidence 0.0 — letting the blunter one assert "different
    # field" inverts which classifier we trust.
    #
    # Measured on a live account whose whole resume is "Assistant Engineer" and
    # nineteen skills: 280 of 400 core-tech postings came back `unrelated`, and
    # the account topped out at 77 with nothing above 80. Not knowing must cost
    # what not knowing costs, which is `unknown` (0.60).
    #
    # This does not touch the cross-domain veto. A licensed teacher's resume
    # IS confidently classified — `classify_resume` returns `non_tech` with a
    # named domain — and `role_alignment` answers that in its own branch before
    # this function is ever reached.
    res_tax = prof.get("tech") or {}
    confident = (float(res_tax.get("classification_confidence") or 0.0) >= 0.7
                 and bool(res_tax.get("role_families")
                          or res_tax.get("role_specialties")
                          or res_tax.get("non_tech_domain")))
    if not confident:
        return None
    return ("unrelated", 0.08,
            "This role is in a different field from your background.")


#: A tie-break may lift a tier's weight toward, but never past, the next
#: tier's floor. Without this a two-word title overlap could carry a
#: `same_family` match above an `adjacent_specialty` one.
_TIER_CEILING: Dict[str, float] = {
    "adjacent_specialty": 0.92,
    "same_family": 0.78,
    "adjacent_family": 0.54,
    "unknown": 0.66,
}


# Smallest requirement list a coverage RATIO is computed over. See `_coverage`.
_MIN_COVERAGE_DENOM = 3


def _coverage(reqs_list: Sequence[str], prof: Dict[str, Any]
              ) -> Tuple[float, List[str], List[str]]:
    """(0..1 coverage, covered names, missing names).

    Applied evidence counts 1.0, a bare skills-list claim 0.75. That gap is
    the difference between "I have shipped this" and "I have listed this".

    The DENOMINATOR has a floor of three. Without it a one-item list reads as
    certainty: "Temporary Research Assistant" at the University of Chicago
    published exactly one required skill, "monitoring", the resume happened to
    have it, and one-of-one scored a perfect 30/30 -> a final 86, the single
    highest-ranked row in a cloud engineer's US feed. One word in common is
    not a complete match.

    The floor only touches lists shorter than it, which is the only place the
    ratio is unreliable:

        1 of 1   -> 0.33 instead of 1.00   (the case above)
        2 of 2   -> 0.67 instead of 1.00
        3 of 3   -> 1.00 unchanged
        6 of 12  -> 0.50 unchanged
        12 of 12 -> 1.00 unchanged

    This is the mirror of the floor `jd_match_scorer` documents on the resume
    side of its ratio, applied to the side that actually belongs there: the
    posting's asks.
    """
    if not reqs_list:
        return 0.0, [], []
    exp = prof.get("experience_skills") or set()
    listed = prof.get("listed_skills") or set()
    total = 0.0
    covered: List[str] = []
    missing: List[str] = []
    for skill in reqs_list:
        if skill in exp:
            total += 1.0
            covered.append(skill)
        elif skill in listed:
            total += 0.75
            covered.append(skill)
        else:
            missing.append(skill)
    return total / max(len(reqs_list), _MIN_COVERAGE_DENOM), covered, missing


#: How much of a candidate's elapsed experience counts AS EXPERIENCE FOR THIS
#: ROLE, by role-alignment tier.
#:
#: The defect this fixes
#: ---------------------
#: The experience component measured calendar time and nothing else, so seven
#: years of backend engineering scored FULL MARKS against a senior
#: semiconductor requisition asking for eight. Measured on
#: `evals/eval_fit_score_domains.py` across 115 labelled scenarios: grade-3
#: pairs averaged 19.91 of 20 on this component and grade-0 pairs averaged
#: 16.29 — a separation of 3.6 points out of 20. A component that gives an
#: irrelevant match 81% of its maximum is not measuring fit; it is measuring
#: how long the person has been working, which is the same for every posting
#: they will ever see.
#:
#: Not a second role-alignment penalty. Role alignment answers "is this your
#: discipline"; this answers "does your experience meet what they ask", and
#: the honest answer to the second question depends on the first — seven
#: years of backend is not seven years of ASIC design. The factor is applied
#: ONLY to this component, only downward, and it is deliberately gentle at
#: the near rungs: transferable experience IS experience, and an adjacent
#: specialty keeps 95% of it.
#:
#: `unknown` is 1.00, and that is the load-bearing entry. Not knowing which
#: discipline a posting is in must not cost a candidate their career — the
#: whole `_normalized_score` design is that unknown is EXCLUDED, never priced,
#: and a relevance factor below 1.0 for `unknown` would price it here through
#: the back door on the 43.3% of live postings that state no discipline.
_EXPERIENCE_RELEVANCE: Dict[str, float] = {
    "exact_specialty": 1.00,
    "adjacent_specialty": 0.95,
    "same_family": 0.90,
    "adjacent_family": 0.80,
    "unrelated": 0.55,
    "unknown": 1.00,
}


def _band_only_experience(mx: int, level_gap: Optional[int],
                          job_level: Any, res_level: Any
                          ) -> Optional[Tuple[float, str, bool, bool]]:
    """The seniority-BAND reading of experience, or None when the bands are
    not known on both sides.

    Used twice, which is the point. It is the answer when years are unknown on
    either side, and it is a FLOOR under the years answer when both are known
    - because a résumé that DELETES its dates must never score higher than the
    same résumé with them. Measured: five months of dated internships against
    a "2+ years" posting scored 12.35/20, and the identical résumé with the
    date strings blanked scored 14.40/20, because a `None` falls through to
    this branch and this branch is gentler. Dated evidence was a liability.
    """
    if level_gap is None:
        return None
    # A clear two-plus-band under-level for a senior+ posting is a real signal
    # - the TITLES said it, which is evidence, not absence.
    if level_gap >= 2 and job_level in _SENIOR_PLUS:
        return (mx * 0.30, "Your job titles read below the seniority this role "
                "asks for.", True, True)
    if level_gap <= 0:
        return (mx, f"Your seniority ({res_level}) meets this "
                f"{job_level} role.", False, True)
    if level_gap == 1:
        return (mx * 0.72, f"One seniority band below this {job_level} "
                f"role.", False, True)
    return (mx * 0.40, f"Below the seniority this {job_level} role asks "
            f"for.", False, True)


def _gap_text(gap: float) -> str:
    """A years gap, rounded for a human. `gap` is fractional now (months), and
    "About 2.58 years short" is a precision we have not earned."""
    n = int(round(float(gap)))
    return "a year" if n == 1 else f"{max(1, n)} years"


def _stated_years_short(reqs: Dict[str, Any], prof: Dict[str, Any]) -> Optional[float]:
    """How many years the resume falls short of the minimum the posting
    STATES, from dated months when there are any. None when either side is
    unknown or nothing is stated."""
    want = reqs.get("required_years")
    if not isinstance(want, (int, float)) or isinstance(want, bool):
        return None
    have = prof.get("years")
    months = prof.get("experience_months")
    if isinstance(months, (int, float)) and months >= 0:
        have = float(months) / 12.0
    if not isinstance(have, (int, float)):
        return None
    return float(want) - float(have)


def _score_experience(reqs: Dict[str, Any], prof: Dict[str, Any],
                      alignment: Optional[Dict[str, Any]] = None
                      ) -> Tuple[float, str, bool, bool]:
    """(points, detail, severe_gap_flag, known).

    Scored primarily off the years gap, then corrected by the resume's title
    SENIORITY band, then scaled by how much of that experience is RELEVANT to
    this role (`_EXPERIENCE_RELEVANCE`). Dated-years alone miss the case of
    someone with several noisy years but only ever junior/associate titles
    applying to a Staff role - the band comparison catches that, and the
    symmetric over-qualification case for entry roles.
    """
    mx = COMPONENT_MAX["experience"]
    # FRACTIONAL years, from months, when we have them. `years` is floored for
    # display, and comparing the floor made eleven months of dated work
    # identical to none at all - and strictly worse than an UNDATED résumé,
    # which falls through to the kinder seniority-band branch below. Anything
    # printed still uses the whole-year `years`; only the arithmetic is finer.
    have = prof.get("years")
    _months = prof.get("experience_months")
    if isinstance(_months, (int, float)) and _months >= 0:
        have = round(float(_months) / 12.0, 2)
    want = reqs.get("required_years")
    job_level = reqs.get("job_level")
    res_level = prof.get("level")

    if want is None and job_level in _LEVEL_YEARS:
        want = _LEVEL_YEARS[job_level]
        stated = False
    else:
        stated = want is not None

    # Ordinal band gap (job minus resume). Positive = under-levelled.
    level_gap: Optional[int] = None
    if job_level in _LEVEL_ORDER and res_level in _LEVEL_ORDER:
        level_gap = _LEVEL_ORDER[job_level] - _LEVEL_ORDER[res_level]

    band = _band_only_experience(mx, level_gap, job_level, res_level)
    if have is None or want is None:
        if band is not None:
            return band
        # Genuinely unknown on both axes. 43.3% of the live inventory states no
        # seniority and 92% state no years, so charging this component's
        # neutral 65% to almost every posting was a systematic 7-point tax on
        # every candidate for a gap that is ours, not theirs.
        return 0.0, "Years of experience are not stated on both sides.", False, False

    gap = want - have
    # What the sentence SAYS stays in whole years (and says "under a year"
    # rather than "0 years", which reads as a denial of the internships that
    # produced it). What the arithmetic above uses is the fractional value.
    _shown = prof.get("years")
    have_text = ("under a year" if (_shown is not None and int(_shown) == 0)
                 else f"about {int(_shown) if _shown is not None else have} years")
    if gap <= 0:
        if job_level in EARLY_CAREER_LEVELS and have >= want + 6:
            pts, detail, severe = mx * 0.7, (
                f"You have {have_text}, well above what this entry level "
                f"role asks for."), False
        else:
            pts, detail, severe = float(mx), (
                f"You have {have_text} against roughly {want} asked for."), False
    elif gap <= 1:
        pts, detail, severe = (
            mx * 0.85, f"You have {have_text} against roughly {want} asked for.", False)
    elif gap <= 2:
        pts, detail, severe = (
            mx * 0.65, f"About {_gap_text(gap)} short of the {want} years asked for.",
            False)
    elif gap <= 4:
        pts, detail, severe = (
            mx * 0.35, f"About {_gap_text(gap)} short of the {want} years asked for.",
            False)
    else:
        severe = stated or job_level in _SENIOR_PLUS
        pts, detail, severe = (
            mx * 0.12, f"About {_gap_text(gap)} short of the {want} years asked for.",
            severe)

    # THE NO-PENALTY-FOR-EVIDENCE FLOOR. Removing information from a résumé
    # must never improve its score. The years reading and the band reading are
    # two different scales, and for an early-career candidate the years one is
    # harsher - so a person who DATED their internships scored below the same
    # person who did not. Floored at what the bands alone would have said,
    # never lifted above it, and the band corrections below still apply on top.
    if band is not None and band[0] > pts:
        pts, detail = band[0], band[1]

    # Seniority-band correction. Only ever dampens - it cannot lift a weak
    # years score, so a padded resume can't buy seniority points.
    if level_gap is not None and level_gap >= 2:
        cap = mx * 0.4
        if pts > cap:
            pts, detail = cap, ("Your job titles read well below the seniority this "
                                "role asks for.")
        if job_level in _SENIOR_PLUS:
            severe = True
    elif (level_gap is not None and level_gap == 1 and pts > mx * 0.75
          and job_level not in EARLY_CAREER_LEVELS):
        # One band under is a stretch worth pricing - EXCEPT into an
        # early-career role, where it is the intended progression rather than a
        # gap. Someone whose only titles are internships is precisely who a
        # new-grad requisition is written for, and `resume_level` reads them as
        # `intern`, one band below `entry`. Docking them here punished the
        # candidate for matching the posting.
        pts = mx * 0.75
    elif (level_gap is not None and level_gap <= -2
          and job_level in EARLY_CAREER_LEVELS and pts > mx * 0.7):
        # Markedly over-levelled for an early-career role - a common
        # auto-reject. `EARLY_CAREER_LEVELS`, not `== "entry"`: `intern` is now
        # its own band, and a director applying to an internship is the same
        # mismatch this branch exists to price.
        pts, detail = mx * 0.7, ("Your seniority is well above what this early "
                                 "career role asks for.")

    # Relevance scaling. Applied last, so every branch above is scaled the
    # same way and none of them has to know about it. Never applied to an
    # unscored component (`known=False` returns above), never upward.
    tier = str((alignment or {}).get("tier") or "unknown")
    factor = _EXPERIENCE_RELEVANCE.get(tier, 1.0)
    if factor < 1.0 and pts > 0:
        pts *= factor
        detail = (f"{detail} Counted against a {tier.replace('_', ' ')} match to "
                  f"your background.")
    return pts, detail, severe, True


def _score_domain(reqs: Dict[str, Any], prof: Dict[str, Any]
                  ) -> Tuple[float, str, bool]:
    """(points, detail, known). `known=False` drops the component from BOTH
    sides of the average - see `_normalized_score`."""
    mx = COMPONENT_MAX["domain"]
    job_inds = set(reqs.get("industries") or [])
    res_inds = prof.get("industries") or set()
    if not job_inds or not res_inds:
        return 0.0, "Industry could not be determined on both sides.", False
    shared = job_inds & res_inds
    if shared:
        return float(mx), f"Shared industry context: {', '.join(sorted(shared))}.", True
    return mx * 0.2, "Different industry from your background.", True


def _score_location(reqs: Dict[str, Any], prof: Dict[str, Any], job_location: str
                    ) -> Tuple[float, str, bool, bool]:
    """(points, detail, location_incompatible, known).

    `work_mode` is UNKNOWN on 96.1% of the live inventory. Charging that
    inventory half the location component was not measuring location fit, it
    was measuring our own parsing gap - and it did so on almost every posting
    at once, which is a large part of why nothing reached the top band.
    An unknown work mode is now `known=False`: excluded, not penalised.
    """
    mx = COMPONENT_MAX["location"]
    mode = reqs.get("work_mode")
    if mode == "remote":
        return float(mx), "This role is remote.", False, True
    res_loc = prof.get("location") or ""
    job_loc = _norm(job_location)
    if not res_loc or not job_loc:
        return 0.0, "Location compatibility is unknown.", False, False
    res_states = set(_STATE_RE.findall(res_loc))
    job_states = set(_STATE_RE.findall(job_loc))
    res_city = res_loc.split(",")[0].strip()
    job_city = job_loc.split(",")[0].strip()
    if res_city and res_city == job_city:
        return float(mx), "Same city as your listed location.", False, True
    if res_states & job_states:
        return mx * 0.8, "Same state as your listed location.", False, True
    if mode == "hybrid":
        return (mx * 0.4, "Hybrid role in a different area from your listed location.",
                False, True)
    if mode == "onsite":
        return (mx * 0.2, "Onsite role in a different area from your listed location.",
                True, True)
    # Work mode unknown and the areas differ. We do not know whether that
    # matters, so we do not score it either way.
    return 0.0, "This posting does not state whether the role is remote.", False, False


def _score_education(reqs: Dict[str, Any], prof: Dict[str, Any],
                     license_ok: Optional[bool]) -> Tuple[float, str, bool]:
    """(points, detail, known).

    A posting that names no degree used to score 4/5, never 5/5, because
    `license_ok` is `None` whenever the posting names no licence either -
    which is almost every software posting. Every candidate silently lost a
    point for a requirement nobody stated. Naming no requirement is not a
    requirement the candidate failed.
    """
    mx = COMPONENT_MAX["education"]
    want = int(reqs.get("required_degree_level") or 0)
    have = int(prof.get("degree_level") or 0)
    if license_ok is False:
        return 0.0, "A required credential is not shown on your resume.", True
    if want == 0:
        return float(mx), "No specific degree is required.", True
    if have == 0:
        return 0.0, "Your education level could not be read from the resume.", False
    if have >= want:
        return float(mx), "Your education meets the stated requirement.", True
    if want - have == 1:
        return mx * 0.5, "Your education is one level below the stated requirement.", True
    return mx * 0.2, "Your education is below the stated requirement.", True


# ---------------------------------------------------------------------------
# Bands, confidence, copy
# ---------------------------------------------------------------------------

#: An ineligible candidate can still be shown - people apply to roles they do
#: not formally qualify for, and hiding the posting would be a worse product -
#: but they must never sit in a band that implies they clear screening.
_INELIGIBLE_CEILING = 34   # top of "unlikely match"


def _normalized_score(components: Dict[str, Dict[str, Any]]) -> Tuple[int, float]:
    """Average the components we could actually measure. `(score, breadth)`.

    This is the change that fixes the compressed distribution. Before 2.1
    every component paid out a NEUTRAL fraction when it had no evidence -
    experience 65%, domain 60%, location 60%, education 80%, absent skills
    60% - so a perfect, fully-evidenced match summed to about 86 and a
    typical good one to the low 70s. Roughly twelve points were being deducted
    from every candidate for facts the POSTING never stated: 96.1% of live
    postings do not state work mode, 43.3% state no seniority, 81.5% no
    salary.

    A neutral fraction is still a deduction. The statistically correct
    treatment of a missing feature is to drop it from both the numerator and
    the denominator, which is what this does, and which is what "unknown
    metadata is never converted into a negative signal" actually requires.

    `breadth` is the share of the 100-point frame that had evidence, returned
    so the caller can say how complete the picture was instead of quietly
    baking that into the number.
    """
    earned = sum(c["score"] for c in components.values() if c.get("known"))
    possible = sum(c["max"] for c in components.values() if c.get("known"))
    breadth = round(possible / 100.0, 3)
    if possible <= 0:
        return 0, 0.0
    return int(round(max(0.0, min(100.0, 100.0 * earned / possible)))), breadth


def _eligibility(constraints: Sequence[Dict[str, Any]],
                 alignment: Dict[str, Any],
                 prof: Dict[str, Any],
                 reqs: Dict[str, Any]) -> Tuple[str, List[str]]:
    """`(eligibility, reasons)` — a KNOWN-mismatch gate, never a guess.

    Three things make somebody ineligible, and all three are positive
    findings rather than absences:

    * a confident cross-domain verdict — the résumé is a classroom-teaching
      career and the posting is a backend role. Not "we could not classify
      this résumé", which stays eligible;
    * a named licence the résumé does not evidence anywhere;
    * the résumé stating it needs sponsorship against a posting stating it
      offers none.

    Silence is never a mismatch. A posting requiring a clearance against a
    résumé that simply does not mention one yields `unknown`, which surfaces
    as a requirement to read and costs nothing.
    """
    reasons: List[str] = []
    if not (prof.get("experience_skills") or prof.get("listed_skills")
            or prof.get("titles")):
        return NOT_SCORED, ["No readable evidence on the resume."]

    if alignment.get("cross_domain") and alignment.get("tier") == "unrelated":
        res_tax = prof.get("tech") or {}
        if float(res_tax.get("classification_confidence") or 0) >= 0.7:
            reasons.append(str(alignment.get("detail")
                               or "This role is in a different field."))

    for c in constraints:
        if c.get("status") != "missing":
            continue
        if c.get("type") in ("license", "work_authorization"):
            reasons.append(str(c.get("detail") or c.get("type")))
    return (INELIGIBLE if reasons else ELIGIBLE), reasons[:4]


def band_for(score: int) -> str:
    for floor, name in BANDS:
        if score >= floor:
            return name
    return BANDS[-1][1]


def _confidence(reqs: Dict[str, Any], prof: Dict[str, Any]) -> str:
    signals = 0
    if reqs.get("text_length", 0) >= 400:
        signals += 1
    if len(reqs.get("required_skills") or []) >= 3:
        signals += 1
    if reqs.get("requirements_source") == "sectioned":
        signals += 1
    if prof.get("has_dated_experience"):
        signals += 1
    if reqs.get("role_family") and (prof.get("families") or set()):
        signals += 1
    if signals >= 4:
        return "high"
    if signals >= 2:
        return "medium"
    return "low"


def _humanize(names: Sequence[str], limit: int = 3) -> str:
    items = [str(n) for n in names[:limit] if n]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f" and {items[-1]}"


def _build_explanation(score: int, band: str, reqs: Dict[str, Any],
                       covered: Sequence[str], missing: Sequence[str],
                       role_detail: str, exp_detail: str,
                       constraints: Sequence[Dict[str, Any]]) -> str:
    """One deterministic sentence group. Sentence case, no dashes, no curly
    quotes, no accented characters (platform copy rule)."""
    parts: List[str] = [band.capitalize() + f" at {score} out of 100."]
    parts.extend(c["detail"] for c in constraints
                 if c.get("type") in ("license", "occupation_evidence") and c["status"] != "met")
    required = reqs.get("required_skills") or []
    if required:
        parts.append(
            f"You show {len(covered)} of the {len(required)} requirements this "
            f"posting names" + (f", including {_humanize(covered)}." if covered else "."))
    else:
        parts.append("This posting does not list specific requirements clearly, "
                     "so skill coverage is treated as unknown.")
    parts.append(role_detail)
    parts.append(exp_detail)
    if missing:
        parts.append(f"Not shown on your resume: {_humanize(missing, 4)}.")
    for c in constraints:
        if c.get("status") == "missing" and c.get("type") not in ("license", "occupation_evidence"):
            parts.append(c.get("detail") or "")
    return " ".join(p for p in parts if p).strip()


# ---------------------------------------------------------------------------
# Hard constraints
# ---------------------------------------------------------------------------

def _hard_constraints(reqs: Dict[str, Any], prof: Dict[str, Any],
                      severe_gap: bool, location_bad: bool, unrelated: bool
                      ) -> Tuple[List[Dict[str, Any]], Optional[bool]]:
    """(constraints, license_ok).

    license_ok is True when every named credential is evidenced, False when
    one is definitely absent, None when the resume plausibly holds it but does
    not say so. None never caps: unknown is unknown, not a rejection.
    """
    out: List[Dict[str, Any]] = []
    text = prof.get("all_text") or ""

    license_ok: Optional[bool] = None
    named = reqs.get("licenses") or []
    if named:
        titles_text = _norm(" | ".join(prof.get("titles") or []))
        results: List[Optional[bool]] = []
        for entry in named:
            # Older stored profiles normalized underscores to hyphens.
            key = entry["key"].replace("-", "_")
            if key == _SERIES_KEY:
                evidence = _holds_series_pair(text)
                status = "met" if evidence else "unknown" if prof.get("skills_only") else "missing"
                results.append(None if status == "unknown" else evidence)
                detail = {"met": "Your resume lists the required registrations.",
                          "unknown": "Check your registrations against this requirement.",
                          "missing": "Your resume does not show all required registrations."}[status]
                constraint = {"type": "license", "key": _SERIES_KEY, "status": status,
                              "hard_requirement": True, "detail": f"{entry['label']}. {detail}"}
                if not evidence:
                    cap = "registration_unverified" if status == "unknown" else "license_missing"
                    constraint["cap"] = CONSTRAINT_CAPS[cap]
                out.append(constraint)
                continue
            rule = next((r for r in LICENSE_RULES if r["key"] == key), None)
            if rule is None:
                continue
            if rule["resume"].search(text):
                results.append(True)
                out.append({"type": "license", "key": entry["key"], "status": "met", "hard_requirement": True,
                            "detail": f"{entry['label']} is evidenced on your resume."})
            elif (rule.get("role_evidence") is not None
                  and rule["role_evidence"].search(titles_text)):
                results.append(None)
                out.append({"type": "license", "key": entry["key"], "status": "unknown", "hard_requirement": True,
                            "detail": (f"This posting requires a {entry['label'].lower()}. "
                                       f"Your job titles suggest you hold one, but the "
                                       f"resume does not state it.")})
            else:
                results.append(False)
                out.append({"type": "license", "key": entry["key"], "status": "missing", "hard_requirement": True,
                            "cap": CONSTRAINT_CAPS["license_missing"],
                            "detail": (f"This posting requires a {entry['label'].lower()}, "
                                       f"which is not shown on your resume.")})
        if False in results:
            license_ok = False
        elif results and all(r is True for r in results):
            license_ok = True

    if reqs.get("clearance_required"):
        if _CLEARANCE_RESUME.search(text):
            out.append({"type": "clearance", "status": "met",
                        "hard_requirement": True,
                        "detail": "A security clearance is evidenced on your resume."})
        else:
            # UNKNOWN, not missing. Almost nobody writes "I hold a Secret
            # clearance" on a résumé, and the previous branch read that silence
            # as a definite absence and capped the score at 40 - so a cleared
            # candidate was scored as if they were not, on the strength of a
            # phrase they had no reason to include. There is nothing on a
            # résumé that can CONTRADICT a clearance requirement, so this is
            # surfaced as a requirement to check, not priced as a gap.
            out.append({"type": "clearance", "status": "unknown",
                        "hard_requirement": True,
                        "detail": ("This posting requires an active security "
                                   "clearance. Your resume does not state whether "
                                   "you hold one.")})

    if export_review_required(reqs):
        out.append({"type": "work_authorization", "status": "unknown",
                    "hard_requirement": True,
                    "detail": "Check the employer's export authorization requirements. "
                              "The posting allows an authorization option."})
    elif reqs.get("work_authorization_restricted"):
        if resume_needs_sponsorship(text):
            out.append({"type": "work_authorization", "status": "missing",
                        "hard_requirement": True,
                        "cap": CONSTRAINT_CAPS["work_authorization_conflict"],
                        "detail": ("This employer states it does not sponsor, and your "
                                   "resume indicates sponsorship would be needed.")})
        else:
            out.append({"type": "work_authorization", "status": "unknown",
                        "hard_requirement": True,
                        "detail": ("This employer states it does not sponsor. Your work "
                                   "authorization is not stated on the resume.")})

    if not ((prof.get("experience_skills") or set()) | (prof.get("listed_skills") or set())):
        out.append({"type": "resume_evidence", "status": "missing",
                    "cap": CONSTRAINT_CAPS["insufficient_resume_evidence"],
                    "detail": ("No skills could be read from your resume, so coverage "
                               "of this posting's requirements cannot be assessed.")})

    # Job-side evidence gate. `requirements_source == "none"` means the
    # extractor found no skill, no year count and no credential anywhere in the
    # body, which in practice means there was no usable body: a listing row
    # whose detail fetch was skipped, a board that ships an empty description,
    # or a posting that is pure marketing copy. Everything below the title is
    # then guesswork, and guesswork must not be able to present as a match.
    if not has_job_requirements(reqs):
        out.append({"type": "job_evidence", "status": "missing",
                    "cap": CONSTRAINT_CAPS["insufficient_job_requirements"],
                    "detail": ("This posting does not publish readable requirements, "
                               "so the fit shown is based on the job title alone.")})
    if severe_gap:
        out.append({"type": "experience_gap", "status": "missing",
                    "cap": CONSTRAINT_CAPS["severe_experience_gap"],
                    "detail": "The experience this posting asks for is well above yours."})
    else:
        short = _stated_years_short(reqs, prof)
        if short is not None and short > 1:
            want = reqs.get("required_years")
            key = "experience_short" if short >= 2 else "experience_stretch"
            out.append({"type": key, "status": "missing",
                        "cap": CONSTRAINT_CAPS[key],
                        "detail": (f"This posting asks for {want}+ years; you are about "
                                   f"{_gap_text(short)} short of that.")})
    if location_bad:
        out.append({"type": "location", "status": "missing",
                    "cap": CONSTRAINT_CAPS["location_incompatible"],
                    "detail": "This is an onsite role in a different area from your location."})
    if unrelated:
        out.append({"type": "role", "status": "missing",
                    "cap": CONSTRAINT_CAPS["unrelated_role"],
                    "detail": "This role is in a different field from your background."})
    return out, license_ok


# ---------------------------------------------------------------------------
# Public scoring API
# ---------------------------------------------------------------------------

#: Fields copied out of a `sponsorship_service` signal. An allowlist, so a
#: future field on that document cannot silently start appearing on a score,
#: and so the three that carry the MANDATED FRAMING (`source`, `disclaimer`,
#: `data_vintage`) can never be dropped by accident.
_SPONSORSHIP_PASSTHROUGH = (
    "employer_display", "band", "headline", "summary",
    "approvals_5y", "denials_5y", "approval_rate", "lca_filings_5y",
    "top_titles", "median_wage", "data_vintage", "data_window_years",
    # PROVENANCE. `sponsorship_service.window_of` reads the window off the
    # ROW rather than from a module constant, so these describe the evidence
    # that actually exists. `data_window` is the raw subdocument and is
    # cross-checked in `_employer_sponsorship`.
    "data_window", "data_window_label", "fiscal_years", "data_imported_at",
    "evidence", "naics", "location",
    "source", "disclaimer",
)


def export_review_required(reqs: Dict[str, Any]) -> bool:
    jd = reqs.get("jd") or {}
    return ((jd.get("authorization") or {}).get("requirement") == jd_profile.AUTH_EXPORT_REVIEW
            and (jd.get("sponsorship") or {}).get("status") != jd_profile.SPONSORSHIP_NOT_OFFERED)


def _employer_sponsorship(job: Dict[str, Any], reqs: Dict[str, Any]
                          ) -> Optional[Dict[str, Any]]:
    """The employer's PUBLIC H-1B disclosure history, or None.

    Read from `job["sponsorship_signal"]` - an ALREADY-FETCHED
    `sponsorship_service.get_signal` / `bulk_signals` result. This module does
    no I/O on the scoring path and will not start: a list view fetches the
    whole page's signals in one query and hands them in, exactly as
    `sponsorship_service.attach_signal` is designed for.

    Four rules, all load-bearing:

    1. **It is NOT part of `score`.** `match_score` is one formula (ADR-002)
       and this is not an input to it. It is returned beside `eligibility`,
       which is where a separate question belongs.
    2. **It is NOT a gate.** It can never make anyone ineligible, cap
       anything, or add a constraint. An employer's filing history is a fact
       about the employer's past, not a prediction about this requisition or
       about this person - which is exactly what `sponsorship_service`'s
       docstring mandates, and the `source` + `disclaimer` it ships with are
       passed through so the framing cannot be lost downstream.
    3. **It is NOT a rebuttal.** When the POSTING says it offers no
       sponsorship, that statement stands. `posting_states_no_sponsorship` is
       reported alongside so a reader sees both facts and neither is presented
       as answering the other.
    4. **No signal means None**, never a zero and never an inferred "this
       employer probably does not sponsor". `sponsorship_signals` is keyed on
       a normalized employer name and simply does not cover most employers;
       absence of a row is absence of data.
    """
    raw = (job or {}).get("sponsorship_signal")
    if not isinstance(raw, dict) or not raw:
        return None
    out = {k: raw[k] for k in _SPONSORSHIP_PASSTHROUGH if k in raw}
    if not out:
        return None
    # Renamed on the way out. `sponsorship_service` calls its 0-100 strength
    # `score`, and this dict sits inside a payload whose `score` is the match
    # score; two different numbers under one name in one response is how a UI
    # comes to print the wrong one.
    if "score" in raw:
        out["signal_score"] = raw["score"]
    out["posting_states_no_sponsorship"] = bool(
        (reqs or {}).get("work_authorization_restricted") and not export_review_required(reqs or {}))
    out["affects_match_score"] = False

    # THE WINDOW MUST NOT BE OVERSTATED. The ingested USCIS rows cover ONE
    # fiscal year (`data_window: {fiscal_years: [2026], years: 1,
    # service_claim_years: 5}`) while the service's name for the counts is
    # still `approvals_5y`. `sponsorship_service.window_of` now derives
    # `data_window_years` from the row, so the two normally agree — this is
    # the check that they do. If a row ever arrives whose measured window is
    # SHORTER than the figure published beside it, the measured one is stated
    # and the discrepancy is named, rather than being resolved silently in the
    # larger direction.
    window = raw.get("data_window")
    if isinstance(window, dict):
        measured = window.get("years")
        if isinstance(measured, (int, float)) and measured > 0:
            out["data_window_years_measured"] = int(measured)
            if int(measured) != int(out.get("data_window_years") or 0):
                out["data_window_claim_unverified"] = True
                out["window_note"] = (
                    f"The accompanying copy describes a "
                    f"{out.get('data_window_years')}-fiscal-year window; the "
                    f"loaded disclosure data covers "
                    f"{int(measured)}. Read the counts as the shorter window.")
    return out


def score(resume: Dict[str, Any], job: Dict[str, Any],
          profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Score one parsed resume against one job row.

    `job` reads `description` / `jd_text`, `title`, `location`. `profile` is
    an optional prebuilt `build_resume_profile` result so a batch pays the
    resume analysis once.

    `job["requirements"]` short-circuits extraction. The canonical inventory
    (ADR-003) runs `extract_requirements` ONCE per changed JD at ingest time and
    stores the result on the posting, so the request path can score without ever
    loading the JD body. The stored profile is only trusted when it declares the
    CURRENT `FIT_SCORE_VERSION`; anything older falls through to a live extract,
    which keeps a scorer upgrade from silently serving stale semantics.
    """
    prof = profile if profile is not None else build_resume_profile(resume or {})
    return _score_prepared(prof, **_prepare_job(job or {}))


def abbreviated_manager_level(title, level):
    """Reconcile older generic manager grades with the engineering ladder."""
    if level == "mid" and "mgr" in str(title or "").lower() and title_level(title) == "senior":
        return "senior"
    return level


def _prepare_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve requirements and role taxonomy once per posting, independent of the candidate."""
    jd_text = str(job.get("description") or job.get("jd_text") or "")
    job_title = str(job.get("title") or "")
    job_location = str(job.get("location") or "")

    reqs = _precomputed_requirements(job.get("requirements"))
    if reqs is None:
        reqs = extract_requirements(jd_text, job_title)
    elif "integration architect" in job_title.lower():
        # Correct cached profiles without mutating the input shared across resumes.
        if engineering_specialty(_norm(job_title), _norm(jd_text)) == "architecture":
            reqs = dict(reqs, engineering_specialty="architecture", role_family="software_engineering")

    if reqs.get("score_version") != FIT_SCORE_VERSION and re.search(
            r"\b(?:engineer|developer|devops|systems? administrator|network operations)\b",
            job_title, re.I):
        # Legacy readers mapped every occurrence of triage to a clinical skill.
        for key in ("required_skills", "preferred_skills"):
            if "patient assessment" in (reqs.get(key) or []):
                reqs = {**reqs, key: [s for s in reqs[key] if s != "patient assessment"]}

    # Keep the historical preferred-years fallback in extraction for callers
    # that use it as a hint. It must never create a minimum or a seniority gap.
    years = (reqs.get("jd") or {}).get("experience") or {}
    preferred_only = (years.get("min_years") is None and years.get("preferred_years") is not None
                      and years["preferred_years"] == reqs.get("required_years"))
    if preferred_only:
        reqs = dict(reqs, required_years=None, job_level=title_level(job_title))

    level = abbreviated_manager_level(job_title, reqs.get("job_level"))
    if level != reqs.get("job_level"):
        reqs = dict(reqs, job_level=level)
    if not reqs.get("focus_area"):
        # A null focus from an older reader is not evidence against a specialty.
        # Recheck the title and available duties without fetching a body at request time.
        duties = _split_sections(_norm(jd_text))[0] if jd_text else "\n".join(reqs.get("required_skills") or [])
        focus = role_focus.identify(_norm(job_title), duties)
        if focus:
            reqs = dict(reqs, focus_area=focus)
    return dict(job=job, reqs=reqs, job_title=job_title, job_location=job_location,
                years=years, preferred_only=preferred_only, job_tax=job_taxonomy(job, reqs, job_title),
                job_family=effective_role_family(reqs, job_title))


def _resolve_choices(skills, groups, prof):
    """Count an explicit OR once, using the strongest evidence on one resume.

    Never pool resumes, combine preferred with required, or change cached
    lists. Overlapping groups are ambiguous so leave those skills alone.
    """
    if not groups or not skills:
        return skills
    applied = prof.get("experience_skills") or set()
    listed = prof.get("listed_skills") or set()
    choices = [group for group in groups if isinstance(group, list) and 2 <= len(group) <= 10
               and all(isinstance(s, str) and s in skills for s in group)]
    selected = {}
    for group in choices:
        if any(other is not group and set(group).intersection(other) for other in choices):
            continue
        best = max(group, key=lambda s: (s in applied, s in listed))
        selected.update(dict.fromkeys(group))
        selected[group[0]] = best if best in applied or best in listed else " or ".join(group)
    return [selected.get(s, s) for s in skills if selected.get(s, s)]


def _score_prepared(prof: Dict[str, Any], *, job: Dict[str, Any], reqs: Dict[str, Any],
                    job_title: str, job_location: str, years: Dict[str, Any],
                    preferred_only: bool, job_tax: Dict[str, Any],
                    job_family: Optional[str]) -> Dict[str, Any]:
    jd = reqs.get("jd") or {}
    degree_path = (jd.get("education") or {}).get("masters_waives_years")
    if degree_path and (prof.get("degree_level") or 0) >= 3:
        reqs = dict(reqs, required_years=0)
    groups = jd.get("skill_alternatives") if jd.get("v") == jd_profile.JD_PROFILE_VERSION else None
    required = _resolve_choices(reqs.get("required_skills") or [], groups, prof)
    preferred = _resolve_choices(reqs.get("preferred_skills") or [], groups, prof)
    if groups:
        reqs = dict(reqs, required_skills=required, preferred_skills=preferred)

    role_pts, role_detail, unrelated, alignment = _score_role(
        reqs, prof, job_title, job_tax, job_family=job_family)
    req_cov, req_covered, req_missing = _coverage(required, prof)
    req_pts = (req_cov * COMPONENT_MAX["required_skills"]) if required else 0.0
    pref_cov, pref_covered, pref_missing = _coverage(preferred, prof)
    pref_pts = (pref_cov * COMPONENT_MAX["preferred_skills"]) if preferred else 0.0
    exp_pts, exp_detail, severe_gap, exp_known = _score_experience(
        reqs, prof, alignment)
    if degree_path and reqs.get("required_years") == 0:
        exp_detail = "Your degree satisfies the alternative to the stated experience requirement."
    if preferred_only and not exp_known:
        exp_detail = f"The stated experience is preferred ({years['preferred_years']} years)."
    dom_pts, dom_detail, dom_known = _score_domain(reqs, prof)
    loc_pts, loc_detail, location_bad, loc_known = _score_location(
        reqs, prof, job_location)

    # Generic or incidental skill overlap cannot reverse an occupational conflict.
    unrelated = unrelated and (req_cov < 0.35 or alignment.get("cross_domain"))
    constraints, license_ok = _hard_constraints(
        reqs, prof, severe_gap, location_bad, unrelated)
    focus = role_focus.missing(reqs.get("focus_area"), prof.get("all_text") or "")
    if focus:
        if alignment.get("tier") == "exact_specialty":
            role_detail = "Your background matches the broader field."
            role_pts = min(role_pts, COMPONENT_MAX["role_alignment"] * 0.7)
            alignment = dict(alignment, tier="same_family", detail=role_detail,
                             weight=0.7, effective_weight=0.7, matched=None)
        constraints.append({
            "type": "occupation_evidence", "status": "missing", "hard_requirement": False,
            "cap": CONSTRAINT_CAPS["occupation_evidence"],
            "detail": f"This role focuses on {focus}. Your resume shows too little evidence of that specialty.",
        })
    elif reqs.get("focus_area") and len(_hard_skills(required)) >= 3 and req_cov < 2 / 3:
        # A relevant project alone cannot establish strong fit when several
        # of the role's requirements are absent or only listed as skills.
        constraints.append({
            "type": "specialty_depth", "status": "missing", "hard_requirement": False,
            "cap": CONSTRAINT_CAPS["specialty_depth"],
            "detail": "Your resume mentions this specialty but shows limited coverage of its requirements.",
        })
    # Require a platform named as part of the occupation, not just the
    # organization or team after a comma (e.g. Software Engineer, AWS).
    if not focus and req_missing:
        platform = re.search(r"\b(azure|aws|gcp|kubernetes|terraform|salesforce) "
                             r"(?:devops|cloud|data|platform|developer|architect|engineer)\b",
                             job_title.lower().split(",")[0])
        if platform and platform[1] in req_missing:
            constraints.append({
                "type": "title_skill", "status": "missing", "hard_requirement": False,
                "cap": CONSTRAINT_CAPS["title_skill"],
                "detail": f"The title emphasizes {platform[1]}, which is missing from this resume.",
            })
    # A completed doctorate is a specific credential. An internship can be
    # seeking students still pursuing one. Missing education is inconclusive.
    education = (reqs.get("jd") or {}).get("education") or {}
    if (education.get("min_level") == 4 and reqs.get("required_degree_level") == 4
            and education.get("equivalent_experience_accepted") is False
            and reqs.get("job_level") != "intern" and not reqs.get("enrollment_required")
            and 0 < (prof.get("degree_level") or 0) < 4):
        constraints.append({
            "type": "occupation_evidence", "status": "missing", "hard_requirement": False,
            "cap": CONSTRAINT_CAPS["occupation_evidence"],
            "detail": "The posting lists a doctorate as the minimum. Your resume shows a lower degree. "
                      "Check the education requirement before applying.",
        })
    from services import opportunity_recall
    for key in sorted(opportunity_recall.verification(reqs, prof)):
        if key == "doctorate" and education.get("min_level") == 4:
            continue
        if key == "enrollment" and reqs.get("enrollment_required"):
            continue
        if key == "clearance" and reqs.get("clearance_required"):
            continue
        constraints.append({
            "type": "occupation_evidence", "status": "unknown", "hard_requirement": True,
            "cap": CONSTRAINT_CAPS["occupation_evidence"],
            "detail": f"Verify the required {key} qualification. It is unconfirmed on this resume.",
        })
    if reqs.get("citizenship_required"):
        constraints.append({
            "type": "citizenship", "status": "unknown", "hard_requirement": True,
            "detail": "This posting requires US citizenship. Confirm that you meet this condition.",
        })
    if reqs.get("enrollment_required"):
        constraints.append({
            "type": "enrollment", "status": "unknown", "hard_requirement": True,
            "detail": "Check the required enrollment dates and program against your current student status.",
        })
    # A high experience or education score can dominate when the occupation
    # is unknown. Require several actual asks and evidence of both fields.
    if (not focus and alignment.get("tier") in ("unknown", "adjacent_family") and len(required) >= _MIN_COVERAGE_DENOM
            and reqs.get("requirements_source") not in ("none", "preferred_only")):
        family = job_family
        backgrounds = set(prof.get("families") or ())
        # Payroll is specific evidence for payroll work, but it is a shared
        # administrative duty on store management and sales descriptions.
        shared = {"payroll"} if family in {"retail", "sales"} else set()
        # Monitoring operations or occupancy is not evidence of software
        # observability. Keep monitoring specific for infrastructure jobs.
        if family == "operations":
            shared.add("monitoring")
        specific = set(_hard_skills(req_covered)) - shared
        if (family and family != "other" and backgrounds and family not in backgrounds
                and not RELATED_FAMILIES.get(family, set()).intersection(backgrounds)
                and not specific and (_hard_skills(req_missing) or shared.intersection(req_covered))):
            constraints.append({
                "type": "occupation_evidence", "status": "missing", "hard_requirement": False,
                "cap": CONSTRAINT_CAPS["occupation_evidence"],
                "detail": "The job and resume point to different fields. There is too little "
                          "evidence of role-specific skills to rate this a possible match.",
            })
    edu_pts, edu_detail, edu_known = _score_education(reqs, prof, license_ok)

    components = {
        "role_alignment": {"score": round(role_pts, 2),
                           "max": COMPONENT_MAX["role_alignment"],
                           "known": alignment.get("tier") != "unknown",
                           "detail": role_detail},
        "required_skills": {"score": round(req_pts, 2),
                            "max": COMPONENT_MAX["required_skills"],
                            "known": bool(required),
                            "detail": (f"{len(req_covered)} of {len(required)} required "
                                       f"items evidenced.") if required
                            else "This posting names no clear required skills."},
        "experience": {"score": round(exp_pts, 2),
                       "max": COMPONENT_MAX["experience"], "known": exp_known,
                       "detail": exp_detail},
        "preferred_skills": {"score": round(pref_pts, 2),
                             "max": COMPONENT_MAX["preferred_skills"],
                             "known": bool(preferred),
                             "detail": (f"{len(pref_covered)} of {len(preferred)} preferred "
                                        f"items evidenced.") if preferred
                             else "This posting names no separate preferred skills."},
        "domain": {"score": round(dom_pts, 2), "known": dom_known,
                   "max": COMPONENT_MAX["domain"], "detail": dom_detail},
        "location": {"score": round(loc_pts, 2), "known": loc_known,
                     "max": COMPONENT_MAX["location"], "detail": loc_detail},
        "education": {"score": round(edu_pts, 2), "known": edu_known,
                      "max": COMPONENT_MAX["education"], "detail": edu_detail},
    }

    final, evidence_breadth = _normalized_score(components)

    applied_caps: List[str] = []
    for c in constraints:
        cap = c.get("cap")
        if cap is not None and final > cap:
            final = int(cap)
            applied_caps.append(str(c.get("type")))

    eligibility, ineligible_reasons = _eligibility(
        constraints, alignment, prof, reqs)
    if evidence_breadth <= 0.0 and eligibility == ELIGIBLE:
        # Nothing on either side could be measured, so `final` is 0 by
        # arithmetic rather than by judgement. A 0 renders as "unlikely
        # match", which is a claim; "not scored" is the true one. Same rule
        # as no-parsed-resume: never print a number we did not measure.
        eligibility = NOT_SCORED
        ineligible_reasons = ["Nothing on this posting could be compared "
                              "against your resume."]
    if eligibility == INELIGIBLE and final > _INELIGIBLE_CEILING:
        final = _INELIGIBLE_CEILING

    band = band_for(final)
    # A posting we could not read requirements from cannot yield a confident
    # number no matter how much the resume side lit up - the comparison had
    # nothing real on the job side. Floor the confidence so the UI never
    # presents a title-only guess as anything better than low confidence.
    confidence = _confidence(reqs, prof) if has_job_requirements(reqs) else "low"
    covered_all = req_covered + [p for p in pref_covered if p not in req_covered]
    missing_all = req_missing + [p for p in pref_missing if p not in req_missing]

    strengths: List[str] = []
    if req_covered:
        strengths.append(f"Covers {_humanize(req_covered, 3)} from the required list.")
    if components["role_alignment"]["score"] >= COMPONENT_MAX["role_alignment"] * 0.85:
        strengths.append("Role family matches your background.")
    if components["experience"]["score"] >= COMPONENT_MAX["experience"] * 0.85:
        strengths.append("Experience level lines up with the posting.")
    if pref_covered:
        strengths.append(f"Also covers preferred items: {_humanize(pref_covered, 3)}.")

    missing_requirements = [c["detail"] for c in constraints
                            if c.get("type") == "license" and c["status"] != "met"]
    missing_requirements.extend(req_missing[:8])
    for c in constraints:
        if c.get("status") == "missing" and c.get("type") not in ("role", "license"):
            missing_requirements.append(str(c.get("detail") or ""))

    explanation = _build_explanation(
        final, band, reqs, req_covered, req_missing, role_detail, exp_detail, constraints)

    return {
        # --- v2 contract --------------------------------------------------
        "score": final,
        "band": band,
        "confidence": confidence,
        "score_version": FIT_SCORE_VERSION,
        # NOT a second score. `score` answers "how well does this fit"; this
        # answers "may this person be considered at all", which a number
        # cannot express - see the ELIGIBLE/INELIGIBLE/NOT_SCORED note above.
        "eligibility": eligibility,
        "ineligible_reasons": ineligible_reasons,
        # Employer H-1B disclosure history, passed through UNCHANGED from
        # `sponsorship_service`. Beside `eligibility`, never inside `score`.
        # See `_employer_sponsorship`.
        "employer_sponsorship": _employer_sponsorship(job, reqs),
        # How much of the 100-point frame had evidence on both sides. The
        # score is an average over exactly these components, so a reader can
        # tell "80 out of a complete picture" from "80 out of half of one"
        # without either being penalised for the other's gaps.
        "evidence_breadth": evidence_breadth,
        "role_alignment": alignment,
        "job_taxonomy": job_tax,
        "resume_taxonomy": {k: (prof.get("tech") or {}).get(k)
                            for k in RESUME_TAXONOMY_KEYS},
        "components": components,
        "component_scores": {k: v["score"] for k, v in components.items()},
        "evidence": {
            "required_skills": required,
            "preferred_skills": preferred,
            "missing_required": req_missing,
            "covered_required": req_covered,
            "covered_preferred": pref_covered,
            "required_coverage": round(req_cov, 3),
            "preferred_coverage": round(pref_cov, 3),
            "requirements_source": reqs.get("requirements_source"),
            # The family the score was computed from, which is not always the
            # one stored on the posting — see `effective_role_family`.
            "job_role_family": job_family,
            "resume_role_families": sorted(prof.get("families") or set()),
            "resume_years": prof.get("years"),
            "required_years": reqs.get("required_years"),
            "job_level": reqs.get("job_level"),
            "work_mode": reqs.get("work_mode"),
            "content_hash": reqs.get("content_hash"),
        },
        "strengths": strengths,
        "missing_requirements": missing_requirements,
        "hard_constraints": constraints,
        "applied_caps": applied_caps,
        "explanation": explanation,
        # --- legacy field names kept so existing card builders keep working -
        "match_score": final,
        "matched_skills": covered_all[:12],
        "missing_top": missing_all[:8],
        "explain": f"{len(req_covered)}/{len(required)} required" if required
        else "no-jd-requirements",
    }


def score_one(
    jd_text: str = "",
    title: str = "",
    resume_skills: Optional[Sequence[str]] = None,
    *,
    resume: Optional[Dict[str, Any]] = None,
    job: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
    resume_titles: Optional[Sequence[str]] = None,
    resume_years: Optional[int] = None,
    location: str = "",
) -> Dict[str, Any]:
    """Drop-in replacement for `jd_match_scorer.score_one` that also accepts
    the full parsed resume.

    Callers that pass only `resume_skills` degrade gracefully: those skills
    are treated as listed claims, never as applied experience.
    """
    job_row = dict(job or {})
    job_row.setdefault("description", jd_text)
    job_row.setdefault("title", title)
    if location:
        job_row.setdefault("location", location)

    if resume is not None:
        return score(resume, job_row, profile=profile)
    if profile is not None:
        return score({}, job_row, profile=profile)
    prof = _profile_from_skills(resume_skills or [], resume_titles, resume_years)
    return score({}, job_row, profile=prof)


def score_batch(resume: Dict[str, Any], items: Iterable[Dict[str, Any]],
                target_roles: Sequence[Any] = ()
                ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Score many postings against one resume. The resume profile is built
    once; requirement extraction is memoised per JD."""
    prof = build_resume_profile(resume or {}, target_roles)
    out: Dict[str, Dict[str, Any]] = {}
    for it in items or []:
        jid = str(it.get("id") or it.get("job_id") or it.get("url") or "")
        if not jid:
            continue
        out[jid] = score(resume or {}, it, profile=prof)
    meta = _batch_meta(prof)
    return out, meta


def load_structured_for_user(user_email: str) -> Dict[str, Any]:
    """The caller's ACTIVE parsed resume, or `{}`.

    Resolves users.active_resume_id -> resume_assets via resume_access (v3).
    `{}` means "there is no parsed resume", which every caller MUST treat as
    "do not produce a score" - not as "score against an empty resume", which
    awards the neutral 60% credit in four components and lands around 60-72.
    """
    try:
        from services import resume_access
        record = resume_access.get_active_structured(user_email)
        return (record or {}).get("structured") or {}
    except Exception as e:
        logger.warning("fit_score: could not load active resume for %s: %s",
                       user_email, type(e).__name__)
        return {}


def load_target_roles(user_email: str) -> List[str]:
    """The caller's DECLARED target roles from onboarding, or `[]`.

    `user_preferences.target_roles` is written by `POST /api/auth/preferences`
    and, until 2.2, NOTHING in the scoring path read it - only career_paths,
    differentiation, trend_signal and career_readiness did. A user who told us
    in onboarding that they are applying for "Data Scientist / Machine
    Learning Engineer / AI Engineer" was ranked as though they had said
    nothing.

    Never raises and never blocks a score: a missing collection, a missing
    document or a malformed value all return `[]`, which
    `classify_resume` reads as "no declared targets".

    The filter is an equality on a string the caller was authenticated as, so
    it cannot reach an operator position; the value is str()-cast anyway.
    """
    email = str(user_email or "").strip()
    if not email:
        return []
    try:
        from utils.db_connect import DBConnect
        doc = DBConnect().get_db()["user_preferences"].find_one(
            {"user_email": email}, {"target_roles": 1, "_id": 0}) or {}
    except Exception as exc:
        logger.debug("fit_score.load_target_roles(%s): %s", email,
                     type(exc).__name__)
        return []
    roles = doc.get("target_roles")
    if not isinstance(roles, (list, tuple)):
        return []
    return [str(r).strip() for r in roles if str(r or "").strip()][:12]


def load_profile_for_user(user_email: str) -> Optional[Dict[str, Any]]:
    """`build_resume_profile` for the caller's active resume, or None.

    ONE definition of "this account cannot be scored yet", shared by every
    display path (`/api/jobs/search`, the inventory feed, the pipeline
    match-score endpoint). None is the honest answer and must surface as "not
    scored" in the UI; it must NEVER be replaced by a number.
    """
    if not user_email:
        return None
    structured = load_structured_for_user(user_email)
    if not structured:
        return None
    return build_resume_profile(structured, load_target_roles(user_email))


def unscored_meta() -> Dict[str, Any]:
    """The batch meta for an account with no parsed resume."""
    return {"score_version": FIT_SCORE_VERSION, "resume_skill_count": 0,
            "has_resume": False, "resume_years": None,
            "resume_role_families": []}


def score_batch_for_user(user_email: str, items: Iterable[Dict[str, Any]]
                         ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """`score_batch` against the caller's ACTIVE parsed resume.

    Resolves users.active_resume_id -> resume_assets via resume_access (v3),
    exactly as the legacy jd_match_scorer did. A caller with no parsed resume
    gets empty scores and `has_resume: False` rather than a fabricated one.
    """
    structured = load_structured_for_user(user_email)
    if not structured:
        return {}, unscored_meta()
    return score_batch(structured, items,
                       target_roles=load_target_roles(user_email))


def _batch_meta(prof: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "score_version": FIT_SCORE_VERSION,
        "resume_skill_count": len(prof["experience_skills"] | prof["listed_skills"]),
        "has_resume": bool(prof["experience_skills"] or prof["listed_skills"]
                           or prof["titles"]),
        "resume_years": prof["years"],
        "resume_role_families": sorted(prof["families"]),
    }


# ---------------------------------------------------------------------------
# Multi-resume scoring (resume-set aware)
# ---------------------------------------------------------------------------
# `load_profile_for_user` scores against users.active_resume_id ALONE. That is
# right for a one-resume account and wrong for every other one: a user who
# keeps a Backend, an AI-Platform and a Cloud-Platform resume is scored on
# whichever file happens to be active, so a backend posting is matched against
# the cloud resume and loses required-skill coverage it actually has. Measured
# on live data (2026-09-01, a 6-resume account): role_alignment sat at 24.7/25
# and experience at 17.0/20 while required_skills returned 14.1/30 and
# preferred_skills 5.1/10 — i.e. the entire deficit was skill coverage the
# other resumes carried.
#
# `base_resume_selector` already ranks every asset with this same engine, but
# only at TAILOR time. This is that idea moved to the scoring path: score the
# posting against each parsed resume and keep the best verdict, which is also
# the honest one — "can this candidate do this job" is a question about the
# person, not about which file is currently pinned.
#
# Reuse profiles across requests and the posting analysis across profiles.

# (user_email, fingerprint) -> [{resume_id, filename, profile}]. Module scope so
# a warm Lambda container and the long-lived ingest process both reuse it. Only
# ever grows by one entry per user per resume-set change; `_PROFILES_MAX` bounds
# it so a long-lived process cannot accumulate every user who ever searched.
_PROFILES_CACHE: "OrderedDict[Tuple[str, str], List[Dict[str, Any]]]" = OrderedDict()
_PROFILES_MAX = int(os.environ.get("FIT_PROFILE_CACHE_MAX", "") or 256)
_PROFILES_LOCK = threading.Lock()


def _profiles_cache_get(key: Tuple[str, str]) -> Optional[List[Dict[str, Any]]]:
    with _PROFILES_LOCK:
        hit = _PROFILES_CACHE.get(key)
        if hit is not None:
            _PROFILES_CACHE.move_to_end(key)
        return hit


def _profiles_cache_put(key: Tuple[str, str], value: List[Dict[str, Any]]) -> None:
    with _PROFILES_LOCK:
        _PROFILES_CACHE[key] = value
        _PROFILES_CACHE.move_to_end(key)
        while len(_PROFILES_CACHE) > _PROFILES_MAX:
            _PROFILES_CACHE.popitem(last=False)


def reset_profiles_cache() -> None:
    """Test hook / explicit invalidation (the cache is otherwise process-wide)."""
    global _BOARD_SCORE_BYTES
    with _PROFILES_LOCK:
        _PROFILES_CACHE.clear()
    with _BOARD_SCORE_LOCK:
        _BOARD_SCORES.clear()
        _BOARD_SCORE_BYTES = 0


def load_profiles_for_user(user_email: str) -> List[Dict[str, Any]]:
    """One built profile per parsed resume, active resume FIRST.

    Returns `[]` for an account with no parsed resume — the same "cannot be
    scored" signal `load_profile_for_user` returns None for. Ordering matters:
    ties are broken toward the active resume, so a user who pinned a file still
    sees that file credited when two resumes score identically.
    """
    if not user_email:
        return []
    try:
        from services import resume_access
        from services.job_title_seed import fingerprint_assets

        assets = resume_access.list_parsed_assets(user_email)
    except Exception as exc:
        logger.warning("fit_score: could not list resumes for %s: %s",
                       user_email, type(exc).__name__)
        return []
    if not assets:
        return []

    # Declared targets are an INPUT to every profile below, so they belong in
    # the cache key. Without them, editing onboarding would leave every cached
    # profile stale until a résumé changed.
    target_roles = load_target_roles(user_email)
    fp = ""
    try:
        fp = fingerprint_assets(assets)
    except Exception:
        fp = ""
    if fp and target_roles:
        fp = fp + ":" + hashlib.sha1(
            "\x00".join(target_roles).encode("utf-8", "replace")).hexdigest()[:12]
    try:
        active_id = resume_access.get_active_resume_id(user_email) or ""
    except Exception:
        active_id = ""
    key = (user_email, f"{fp}:{active_id}")
    if fp:
        hit = _profiles_cache_get(key)
        if hit is not None:
            return hit

    # The active resume wins ties, followed by the most recently parsed.
    ordered = sorted(assets, key=lambda a: str(a.get("resume_id") or "") != active_id)

    built: List[Dict[str, Any]] = []
    for asset in ordered:
        structured = asset.get("structured")
        if not isinstance(structured, dict) or not structured:
            continue
        try:
            profile = build_resume_profile(structured, target_roles)
        except Exception as exc:
            logger.warning("fit_score: profile build failed for resume %s: %s",
                           asset.get("resume_id"), type(exc).__name__)
            continue
        if not profile:
            continue
        built.append({
            "resume_id": str(asset.get("resume_id") or ""),
            "filename": str(asset.get("filename") or ""),
            "profile": profile,
        })

    if fp:
        _profiles_cache_put(key, built)
    return built


def best_profile_meta(profiles: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Batch meta for a resume SET: the union of what we know about the person.

    `_batch_meta` describes one resume. A set-aware caller reports the union so
    "has_resume" and the role families reflect every file, not the pinned one.
    """
    if not profiles:
        return unscored_meta()
    skills: set = set()
    families: set = set()
    years: Optional[int] = None
    for entry in profiles:
        prof = entry.get("profile") or {}
        skills |= (prof.get("experience_skills") or set())
        skills |= (prof.get("listed_skills") or set())
        families |= (prof.get("families") or set())
        y = prof.get("years")
        if isinstance(y, int) and (years is None or y > years):
            years = y
    return {
        "score_version": FIT_SCORE_VERSION,
        "resume_skill_count": len(skills),
        "has_resume": bool(skills or families),
        "resume_years": years,
        "resume_role_families": sorted(families),
        "resume_count": len(profiles),
    }


# One process, no database writes. The inventory is still read and filtered
# on every scan. Only the pure comparison of an unchanged posting against
# the exact ordered set of prepared resumes can be reused.
_BOARD_SCORES = OrderedDict()
_BOARD_SCORE_LOCK = threading.Lock()
_BOARD_SCORE_LIMIT = 56 * 1024 * 1024
_BOARD_SCORE_BYTES = 0


def board_score_namespace(email, profiles):
    if not email or not profiles:
        return None
    try:
        # Only hash the inputs. Neither the email nor the profiles are stored.
        return hashlib.sha256(pickle.dumps((FIT_SCORE_VERSION, email, profiles))).digest()
    except (TypeError, ValueError, pickle.PickleError, AttributeError, RecursionError):
        return None


def _board_score_read(namespace, posting):
    try:
        key = hashlib.sha256(namespace + pickle.dumps(posting)).digest()
    except (TypeError, ValueError, pickle.PickleError, AttributeError, RecursionError):
        return None, None
    with _BOARD_SCORE_LOCK:
        data = _BOARD_SCORES.get(key)
        if data is not None:
            _BOARD_SCORES.move_to_end(key)
    # Each caller gets independent nested data, including evidence and caps.
    return key, BSON(zlib.decompress(data)).decode() if data is not None else None


def _board_score_write(key, verdict):
    global _BOARD_SCORE_BYTES
    try:
        data = BSON.encode(verdict)
    except (BSONError, OverflowError, TypeError, ValueError):
        return
    if len(data) > 64 * 1024:
        return
    data = zlib.compress(data, 1)
    with _BOARD_SCORE_LOCK:
        if key in _BOARD_SCORES:
            return
        _BOARD_SCORES[key] = data
        _BOARD_SCORE_BYTES += len(data)
        while _BOARD_SCORE_BYTES > _BOARD_SCORE_LIMIT or len(_BOARD_SCORES) > 32768:
            _BOARD_SCORE_BYTES -= len(_BOARD_SCORES.popitem(last=False)[1])


def score_one_best(
    profiles: List[Dict[str, Any]],
    *,
    jd_text: str = "",
    title: str = "",
    job: Optional[Dict[str, Any]] = None,
    location: str = "",
    _board_namespace: Optional[bytes] = None,
) -> Optional[Dict[str, Any]]:
    """`score_one` against every resume in the set; the BEST verdict wins.

    The winning verdict carries a `matched_resume` sidecar naming the file that
    produced it, so the UI can say WHICH resume this score belongs to (and the
    tailor step can pre-select it). Returns None for an empty set — the caller
    must render "not scored" rather than invent a number.

    Ties keep the earlier entry, and `load_profiles_for_user` puts the active
    resume first, so a tie resolves to the resume the user pinned.
    """
    if not profiles:
        return None
    best: Optional[Dict[str, Any]] = None
    best_score = -1
    posting = dict(job or {})
    posting.setdefault("description", jd_text)
    posting.setdefault("title", title)
    if location:
        posting.setdefault("location", location)
    key = None
    if _board_namespace is not None:
        key, hit = _board_score_read(_board_namespace, posting)
        if hit is not None:
            return hit
    try:
        prepared = _prepare_job(posting)
    except Exception as exc:
        logger.warning("fit_score: posting analysis failed: %s", type(exc).__name__)
        return None
    for entry in profiles:
        try:
            profile = entry.get("profile")
            if profile is None:
                profile = _profile_from_skills([], None, None)
            verdict = _score_prepared(profile, **prepared)
        except Exception as exc:
            key = None  # Retry this resume next time even if another one wins.
            logger.warning("fit_score: scoring failed for resume %s: %s",
                           entry.get("resume_id"), type(exc).__name__)
            continue
        score_value = int(verdict.get("match_score") or 0)
        if score_value > best_score:
            best_score = score_value
            verdict["matched_resume"] = {
                "resume_id": entry.get("resume_id") or "",
                "filename": entry.get("filename") or "",
            }
            best = verdict
    if best is not None and len(profiles) > 1:
        best["scored_across_resumes"] = len(profiles)
    if key is not None and best is not None:
        _board_score_write(key, best)
    return best
