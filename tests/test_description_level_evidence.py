"""Description fallbacks for records the primary reader leaves unclassified."""
import pytest

from services import fit_score as fs, inventory_feed, job_inventory_service as inv


@pytest.mark.parametrize("text,band", [
    ("Degree and six months of related work experience.", "entry"),
    ("At least 60 months of experience in IT.", "senior"),
    ("Degree and 6 Mons exp.", "entry"),
    ("USExperience: 4+ YearsShift Timing: 1 PM", "mid"),
    ("Minimum of four (4) years of experience implementing solutions.", "mid"),
    ("Experience Quality Assurance & Testing (3+ years)", "mid"),
    ("Needed:Minimum 4-year experience on applications development.", "mid"),
    ("Degree with 1 Yrs. of exp. in CS.", "entry"),
    ("Minimum of 6 months hands-on experience", "entry"),
    ("Degree.Three or more years building and supporting production web applications", "mid"),
    ("경력 7년 이상", "senior"),
    ("Mindestens 5 Jahre Berufserfahrung in der Softwareentwicklung", "senior"),
    ("Mínimo 4 años en desarrollo de software", "mid"),
    ("Mais de 3 anos de experiência profissional", "mid"),
    ("Pelos menos 6 anos de experiência (mínimo)", "senior"),
    ("We are seeking a Senior Triton Compiler and Kernel Engineer.", "senior"),
    ("The company is seeking an experienced Staff Software Engineer.", "staff"),
    ("Our partner is looking for a Mid-Level Bilingual Java & Angular Developer.", "mid"),
    ("Looking for a Desenvolvedor Full Stack Pleno based in Brazil.", "mid"),
    ("An opportunity for a senior .NET Developer.", "senior"),
    ("The ServiceNow Senior Developer position will be responsible for testing.", "senior"),
    ("Deliverables appropriate to an early-career software developer.", "entry"),
    ("As a Early Career Software Engineer within the team", "entry"),
    ("Company US Experience level Mid-level Professional Job type Full-time", "mid"),
    ("Experience level Recent College Graduate Job type Full-time", "entry"),
    ("As an SDE II on this team, you will build tools.", "mid"),
    ("The Software Engineer 2 codes software applications.", "mid"),
    ("As a Security Engineer II at our firm you build apps.", "mid"),
    ("Mexico Software Engineering Internship GUADALAJARA, MX", "intern"),
    ("India Software Engineering Hybrid Entry Level Multiple Cities", "entry"),
])
def test_reader_and_feed_agree(text, band):
    body = "Our software platform. " * 210 + text
    title = "Software Engineer"
    req = fs.extract_requirements(body, title)
    assert req["job_level"] == band
    assert inv.seniority_of(title, description=body) == band
    assert inventory_feed.description_levels(body, title, "Example")["seniority"] == band


@pytest.mark.parametrize("body,whole,minimum,maximum", [
    ("Degree plus six months of related work experience.", None, 0.5, None),
    ("Minimum 12 months experience with the tools.", 1, 1, None),
    ("At least 60 months of experience.", 5, 5, None),
    ("Three to five (3–5) years of experience implementing software.", 3, 3, 5),
    ("Mindestens 4 Jahre Berufserfahrung", 4, 4, None),
])
def test_experience_keeps_precision(body, whole, minimum, maximum):
    req = fs.extract_requirements(body, "Software Developer")
    assert req["required_years"] == whole
    experience = inv._safe_jd_block(req["jd"])["experience"]
    assert (experience["min_years"], experience["max_years"]) == (minimum, maximum)


@pytest.mark.parametrize("title,body", [
    ("Engineer", "One year certificate from college or technical school; or one year to 18 months related experience and/or training."),
    ("Engineer", "The jobholder works as a Junior Landing Gear System Engineer. "
                 "The jobholder works as an Embedded Software Engineer."),
    ("Engineer", "(#SD1) Requires Bachelor+12 months relevant experience. "
                 "(#DBA1) Requires Bachelor+12 months relevant experience."),
    ("Programmer", "Requires EITHER: a Master's degree in Comp Sci, Engineering, "
                   "Business Admin, Technology (Any), or related, OR a Bachelor's "
                   "degree or foreign equivalent in CS plus 60 months experience in IT."),
    ("Engineer", "Posting date: JAN 4TH 2022REQUIREMENTS: at least 12 months of experience."),
    ("Engineer", "Degree plus 6 months experience. Posted on04-10-2024 StatusOpen Leave a reply."),
    ("Engineer", "You will work as a senior manager overseeing a developer."),
    ("Engineer", "Six months of experience would be a plus."),
    ("Engineer", "We are looking for a mid-level developer and a staff engineer."),
    ("Engineer", "Experience: 4+ YearsShift.\nJob level: senior\nCareer level: mid"),
    ("Engineer", "12 months contract duration. Work alongside a senior developer."),
    ("Engineer", "You mentor early-career software developers and work with senior engineers."),
    ("Engineer", "We are looking for a mid-level or senior developer."),
    ("Engineer", "You will report to the Software Engineer 2 in another department."),
    ("Engineer", "A 4-year college degree. We have over 60 years of experience."),
    ("Engineer", "Experience level Experienced Professional Job type Full-time"),
    ("Engineer", "Software Engineering Hybrid Professional Bangalore, IN"),
    ("Engineer", "Software Engineering training program offered to other employees."),
    ("Engineer", "Related jobs: Our partner is looking for a mid-level developer."),
    ("Engineer", "Preferred: 12 months of experience."),
    ("Engineer", "12 months of experience preferred."),
    ("Engineer", "A master's degree OR a bachelor's degree plus 60 months experience in IT."),
    ("Engineer", "Experience: 6 months of experience or 60 months of related work experience."),
    ("Engineer", "We are looking for a mid-level developer or a staff engineer."),
    ("Engineer", "You will mentor a junior developer. Other openings: As a Security Engineer II at HQ"),
    ("Test Req. - do not apply", "As a Security Engineer II at our firm."),
])
def test_no_new_level_from_ambiguous_body(title, body):
    assert fs.extract_requirements(body, title)["job_level"] is None


def test_primary_reading_wins():
    assert fs.extract_requirements("At least 60 months of experience.", "Junior Developer")["job_level"] == "entry"
    assert fs.level_from_signals("Engineer", description="As an SDE II on this team.", required_years=8) == "staff"


@pytest.mark.parametrize("title,body,band,years", [
    ("Software Engineer", "任职要求： 1. 正规院校计算机或相关专业本科及以上学历， 2 年及以上工作经验。熟悉 SQL 者优先。", "entry", 2),
    ("Java Developer", "Наявність досвіду комерційної розробки на мові Java "
     "(версії 11 та вище) терміном не менше 3-х років.", "mid", 3),
    ("Fullstack Cloud Developer", "Din profil: Minst 5 års erfarenhet av molnutveckling.", "senior", 5),
    ("Développeur back-end sénior, plateforme", "Vous développez des services.", "senior", None),
    ("Software Automation Project Engineer", "This role is aimed at newly qualified engineers "
     "and engineers with limited professional experience.", "entry", None),
    ("Dev Degree 2027", "What does a Dev Degree intern do? You will write software.", "intern", None),
])
def test_reviewed_software_evidence(title, body, band, years):
    req = fs.extract_requirements(body, title)
    assert req["job_level"] == band
    assert req["required_years"] == years
    assert inv._safe_jd_block(req["jd"])["experience"]["min_years"] == years
    assert inv.seniority_of(title, description=body) == band
    assert inventory_feed.description_levels(body, title, "Example")["seniority"] == band


@pytest.mark.parametrize("title,body", [
    ("Software Engineer", "任职要求：有 5 年及以上工作经验者优先。"),
    ("Software Engineer", "任职要求：优先考虑， 5 年及以上工作经验。"),
    ("Software Engineer", "任职要求：本科， 5 年及以上工作经验。或硕士 2 年工作经验。"),
    ("Cloud Developer", "Preferred: Din profil: Minst 5 års erfarenhet av utveckling."),
    ("Software Engineer", "任职要求：1-2 年及以上工作经验。"),
    ("Software Engineer", "任职要求：2 年及以上工作经验。或者 5 年及以上工作经验。"),
    ("Cloud Developer", "Meriterande: minst 5 års erfarenhet av utveckling."),
    ("Cloud Developer", "Vi har minst 5 års erfarenhet av utveckling."),
    ("Java Developer", "Підтримка продукту терміном не менше 3-х років."),
    ("Developer", "What does a Dev Degree intern do? You will mentor them."),
    ("Engineer", "This role is aimed at newly qualified engineers and experienced leaders."),
    ("Developer", "You will mentor newly qualified engineers with limited experience."),
    ("Développeur sénior ou confirmé", "Plusieurs niveaux."),
    ("Product Engineering Specialist", "Din profil: Minst 5 års erfarenhet av test."),
    ("Software Engineer", "Own architecture. Lead projects. Mentor the team."),
])
def test_reviewed_evidence_rejects_weak_or_unrelated_statements(title, body):
    req = fs.extract_requirements(body, title)
    assert req["job_level"] is None
    assert req["required_years"] is None
