"""Role-specific evidence that cannot be inferred from a shared language or tool.

Inputs are normalized by fit_score. Only the focus key survives ingestion.
Never use a target role alone as evidence on the candidate side.
"""
import re

# Label, title anchor, optional corroboration in duties, resume evidence.
_RULES = {
    # Require an occupation or a concrete task, not just an employer's industry.
    "dotnet": (".NET development", r"(?:dotnet|(?<=\.)net|asp\.net) (?:developer|software engineer)", None,
               r"(?<=\.)net|dotnet|c(?=#)|c sharp|blazor|entity framework"),
    "azure_data": ("Azure data engineering", r"azure data engineer", None,
                   r"azure|adf|databricks|synapse analytics|microsoft fabric"),
    "vehicle": ("vehicle systems integration",
                r"(?:vehicle|automotive) (?:systems? integration|controls?|calibration|powertrain)|powertrain engineer",
                None, r"vehicle systems?|automotive|powertrain|can ?bus|canalyzer|autosar|simulink|ecu calibration"),
    "semiconductor": ("semiconductor manufacturing",
                      r"wafer (?:yield|fabrication|process\w*)|semiconductor (?:process|yield|failure analysis)|fab process engineer",
                      None, r"wafer\w*|semiconductor\w*|photolithography|microfabrication|ic fabrication|chip yield"),
    "speech": ("speech and audio AI",
               r"(?:voice|audio|speech)[ -](?:ai|ml|recognition|synthesis|processing|models?)|speech[ -]to[ -]text",
               None, r"speech[ -](?:to[ -]text|recognition|processing|synthesis|models?)|text[ -]to[ -]speech|"
               r"(?:voice|audio)[ -](?:ai|agents?|assistants?|walkthroughs?|bots?|models?|processing|inference)|"
               r"conversational ai|asr|tts|whisper|wav2vec|realtime voice"),
    "robotics_work": ("robotics",
                      r"robotics? (?:engineer|scientist|perception|control\w*)|(?:science|research|autonomy).*robotics",
                      None, r"robotics?|ros2?|isaac sim|gazebo|mujoco|sensor fusion|motion planning|autonomous vehicles?"),
    "equipment": ("industrial equipment and processes", r"applications? engineer",
                  r"rotating equipment|mechanical seals|centrifugal pumps|chemical processing",
                  r"rotating equipment|mechanical seals|pumps?|chemical process\w*|mechanical engineering|chemical engineering"),
    "instrumentation": ("industrial controls", r"instrument(?:ation)? (?:and |& )?controls? engineer",
                        None, r"instrumentation|plcs?|scada|industrial automation|control systems?|electrical engineering"),
    "structural": ("structural design", r"structural (?:engineer|designer)", None,
                   r"structural (?:analysis|engineering|design|engineer)|civil engineering|steel design|concrete design|etabs"),
    "water": ("water resources", r"water resources (?:engineer|designer)|hydraulic modeler", None,
              r"water resources|hydrolog\w*|hydraulic\w*|civil engineering|stormwater|hec-ras"),
    "buildings": ("architectural design", r"architectural designer", None,
                  r"architectural (?:design\w*|engineering)|architecture degree|(?:of|in) architecture|building design"),
    "salesforce": ("Salesforce development", r"salesforce (?:apex|developer|engineer|technical lead)", None,
                   r"salesforce|apex triggers?|lightning web components?|visualforce"),
    "robotics": ("robotics simulation", r"simulation.*robotics?|robotics?.*simulation",
                 None, r"robotics?|ros2?|isaac sim|gazebo|mujoco"),
    "compiler": ("compiler development", r"compiler", None,
                 r"compilers?|llvm|mlir|xla|code generation|gcc internals"),
    "quant": ("quantitative trading research", r"quant(?:itative)? research\w*.*trading|trading.*quant(?:itative)? research",
              None, r"quant(?:itative)? (?:research|trad\w*|finance)|options trading|market making|alpha research|backtesting|trading strategies"),
    "native_ios": ("native iOS development", r"ios", r"swift(?:ui)?\b|uikit|objective-c",
                   r"ios|swift(?:ui)?|objective-c|uikit"),
    "native_android": ("native Android development", r"android", r"android sdk|jetpack compose|kotlin",
                       r"android|jetpack compose"),
    "ios": ("iOS development", r"ios", None, r"ios|swift(?:ui)?|objective-c|uikit|react native|flutter"),
    "android": ("Android development", r"android", None, r"android|jetpack compose|react native|flutter"),
    "windows": ("Windows infrastructure", r"windows (?:server|systems?|infrastructure)",
                r"windows server|active directory", r"windows server|active directory|windows (?:admin\w*|systems?)|iis|group policy"),
    "audio": ("audio signal processing", r"test (?:automation )?engineer",
              r"audio signal processing", r"(?:digital|audio) signal processing|dsp|audio engineering"),
    "electronics": ("hardware design", r"hardware (?:developer|design)", r"vlsi|asic|fpga",
                    r"vlsi|asic|fpga|verilog|hardware design|circuit design|rtl design|vhdl"),
    "avionics": ("aircraft systems", r"systems? engineer", r"experience in avionics|f-35|flight control systems",
                 r"avionics|aircraft|electronic control|flight control|f-35|aerospace|do-178\w?"),
    "chemical": ("chemical process engineering", r"(?:development|process) engineer",
                 r"degree in chemical engineering|chemical engineering principles",
                 r"chemical engineering|chemical process\w*|pharmaceutical manufacturing|process chemistry"),
    "quality": ("manufacturing quality", r"quality systems engineer", r"manufacturing quality",
                r"manufacturing quality|quality management systems?|qms|iso ?9001|iatf|six sigma|quality systems engineer"),
    "power": ("power and controls engineering", r"data cent(?:er|re).*power",
              r"controls? (?:models?|systems?)|power systems",
              r"controls? (?:models?|systems?|engineering)|electrical engineering|power systems?|power optimization|hvac"),
    "datacenter": ("physical data center operations", r"data cent(?:er|re):? (?:infrastructure )?engineer",
                   r"racks?|cabling|power and cooling|data center specific hardware",
                   r"data cent(?:er|re) (?:operations?|technician|hardware|engineer)|cabling|rack(?:s|ing)?|colocation|hvac"),
}
_PATTERNS = {key: (label, re.compile(r"\b(?:" + title + r")\b"),
                   re.compile(body) if body else None, re.compile(r"\b(?:" + evidence + r")\b"))
             for key, (label, title, body, evidence) in _RULES.items()}


def identify(title, duties=""):
    for key, (_, title_rx, duty_rx, _) in _PATTERNS.items():
        if not title_rx.search(title):
            continue
        if key in ("ios", "android", "native_ios", "native_android"):
            if key.startswith("native_") and ("react native" in duties or "flutter" in duties):
                continue
            if not re.search(r"\b(?:engineer|developer)\b", title) or ("ios" in title and "android" in title):
                continue
        if duty_rx is None or duty_rx.search(duties):
            return key
    return None


def missing(key, text):
    rule = _PATTERNS.get(key) if isinstance(key, str) else None
    if rule and not rule[3].search(text):
        return rule[0]
    return None
