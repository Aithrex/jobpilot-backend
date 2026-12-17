# Workday employer recovery check, December 16, 2026 (Arizona)

Of the **88 employers including Snap**, 12 supplied usable job records through newly configured employer sites. Six have an index and six expose a subset of listings. Eight already had an alternate seed. The remaining 68 are unresolved, including three where screening stopped before capture.

The sample verified **54 distinct tenant and requisition pairs from 65 successfully recorded detail pages**. The 4,413 listing URLs include older postings and roles handled by other systems. Do not use these figures as production coverage, projected new jobs or a success rate for the whole inventory. The run used local public responses and made no database queries. Overlap with the live registry and production access from the server remain unknown.

## How the sample was measured

The [December discovery report](workday-own-sites-2026-12.md) lists 101 employers whose sampled pages lacked usable JobPosting data. Subtracting the 13 tenants already added to the generated site catalog leaves 88. The check compared those tenants against the existing alternate seeds, reviewed employer domains and sampled public career pages. Incorrect domains were discarded. Where possible the check used the employer's own domain instead.

[Reverse API Engineer 0.17.0](https://github.com/kalil0321/reverse-api-engineer) ran as a research tool in a separate Python environment. A restricted recording adapter used fresh Chromium contexts without a personal profile or stealth modifications. Screening included local replay of public page responses for 77 employers. The 12 positive sites also had fresh browser recordings of public detail pages. These recordings were combined with the corresponding public robots response and listing or sitemap for offline review. The tool did not generate production code or obtain Workday access. This check did not explore logged-in flows, run site scripts or exhaust interactive search and pagination.

A record counted once per tenant and requisition if the configured provider found it in the listing and extracted a title, location, stable ID, at least 300 characters of description and a published date on or after December 10. Samples were selected for recency or visibility, not at random. The date check uses the employer's calendar date. One Parsons request returned 404 and is excluded from the 65 recorded pages. INEOS has mixed hiring systems. A source can pass with partial inventory.

## New sources

The [sample results](workday-employer-samples-2026-12.json) list every requisition that passed, grouped by tenant. The `index_complete` field describes the specified index, independent of how many individual pages were sampled.

The backend reads these through `career-pages` and `job_sitemap`. An index means the reader can enumerate the specified index. It does not establish that the company publishes every job there. Partial sources never mark an absent job closed. All 12 use the employer's URL and tenant for the unified feed. The Workday-only filter remains unchanged.

| Employer | Tenant | Scope | Listing URLs | Sampled | Verified | Example requisition | Evidence |
|---|---|---|---:|---:|---:|---|---|
| [Snap Inc.](https://careers.snap.com/jobs) | snapchat | Index | 191 | 10 | 9 | R0047766 | Use the public /jobs index. Two sampled campaign codes resolve to different Workday requisitions. |
| [ASML](https://www.asml.com/en/job_posting-sitemap.xml) | asml | Index | 899 | 6 | 6 | J-00348869 | English job pages for the ASMLEXT1 board. The open record and the application URL must agree. |
| [Huntington National Bank](https://huntington-careers.com/jobs-site.xml) | huntington | Index | 746 | 6 | 6 | R0077867 | The JSON-LD UUID is local. The apply link supplies the Workday ID. |
| [Parsons](https://jobs.parsons.com/sitemap.xml) | parsons | Index | 1,808 | 5 | 5 | R181782 | Read the job fields embedded in the page and match the requisition to its apply link. |
| [Erickson Senior Living](https://www.ericksonseniorlivingcareers.com/sitemap.xml) | erickson | Index | 551 | 6 | 6 | R0107186 | Exclude category pages and require the named employer and its R-number. Respect the two-second crawl delay. |
| [INEOS](https://careers.ineos.com/sitemap.xml) | ineos | Index | 186 | 6 | 2 | REQ-3028 | The sitemap mixes divisions. Only two sampled roles linked to the confirmed board. Use the visible description. |
| [Regeneron](https://careers.regeneron.com/en/jobs/) | regeneron | Partial | 12 | 6 | 6 | R52921 | Only the initial results page. Match the visible ID with the apply link. |
| [Vanguard](https://www.vanguardjobs.com/) | vanguard | Partial | 4 | 4 | 4 | 180032 | Homepage links only. Match the structured identifier to the employer’s Workday link. |
| [Cleveland Clinic](https://jobs.clevelandclinic.org/) | ccf | Partial | 3 | 3 | 1 | 361269 | Some featured roles use other hiring systems. Require a matching Workday link. |
| [Cleveland-Cliffs](https://careers.clevelandcliffs.com/) | aksteel | Partial | 4 | 4 | 3 | R13450 | Some featured roles lack a Workday link. Reject their local IDs. |
| [DXC Technology](https://careers.dxc.com/) | dxctechnology | Partial | 3 | 3 | 3 | 51596606 | Homepage links only. Match the structured identifier to the employer’s Workday link. |
| [Remitly](https://careers.remitly.com/) | remitly | Partial | 6 | 6 | 3 | R_107001 | Homepage links only. Match the structured identifier to the employer’s Workday link. |

## Already configured and unresolved employers

Existing seeds were checked in code only. They were excluded from the 77 public-page reviews. A missing match describes this sample only. Other public, authorized sources may exist.

| Employer | Tenant | Outcome | Host or existing source | Finding |
|---|---|---|---|---|
| Abbott | abbott | Existing | Phenom | Alternate seed already in the ingestion worker. |
| Advocate Health | aah | Reviewed | careers.advocatehealth.org | The public results page did not provide a matching posting. Clinician jobs use a separate host. |
| Agropur | agropur | Reviewed | www.agropur.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Airbus | ag | Reviewed | www.airbus.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Albany Medical Center | albanymed | Reviewed | www.albanymed.org | Workday reference found. No verified index and employer-hosted job description pair. |
| Allina Health | allina | Reviewed | careers.allinahealth.org | The careers homepage and sitemap index did not supply matched records. |
| Alston & Bird | alston | Reviewed | www.alston.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Alteryx | alteryx | Reviewed | www.alteryx.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Bank of America | ghr | Reviewed | careers.bankofamerica.com | The advertised sitemap names a different environment. No verified production detail. |
| Banner Health | bannerhealth | Reviewed | www.bannerhealth.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Baptist Health | bhs | Reviewed | www.baptisthealth.com | The sampled careers page linked to Workday. No matched detail found. |
| Barclays | barclays | Reviewed | home.barclays | The employer links to search.jobs.barclays. The sampled domain did not supply a confirmed Workday job. |
| Baystate Health | baystatehealth | Reviewed | baystatehealthjobs.com | Workday reference found. No verified index and employer-hosted job description pair. |
| BioMarin | biomarpeople | Reviewed | www.biomarin.com | The job page linked to Jobvite. No Workday match. |
| Bloom Energy | bloomenergy | Reviewed | www.bloomenergy.com | The official careers page links to Workday and staffing firms. No verified local detail. |
| Booz Allen Hamilton | bah | Reviewed | www.boozallen.com | Separate careers.boozallen.com board linked. No matched posting verified. |
| Brown-Forman | bf | Existing | DirectEmployers NLx | Alternate seed already in the ingestion worker. |
| BrowserStack | browserstack | Reviewed | www.browserstack.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Burlington Stores | burlington | Existing | DirectEmployers NLx | Alternate seed already in the ingestion worker. |
| Capital Group | capgroup | Reviewed | www.capitalgroup.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Cherry Bekaert | cbh | Reviewed | www.cbh.com | Separate careers.cbh.com board linked. Ownership of individual Workday records was not verified. |
| CIBC | cibc | Reviewed | www.cibc.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Clayton Homes | claytonhomes | Reviewed | careers.claytonhomes.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Cloudera | cloudera | Reviewed | www.cloudera.com | Workday reference found. No verified index and employer-hosted job description pair. |
| ConocoPhillips | conocophillips | Reviewed | careers.conocophillips.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Cook Children's | cookchildrens | Reviewed | www.cookchildrens.org | Workday reference found. No verified index and employer-hosted job description pair. |
| Corpay | corpay | Reviewed | www.corpay.com | Workday reference found. No verified index and employer-hosted job description pair. |
| DaVita | davita | Existing | Phenom | Alternate seed already in the ingestion worker. |
| Dow | dow | Reviewed | corporate.dow.com | A generic detail template appeared without a specific requisition. |
| eBay | ebay | Stopped | careers.ebayinc.com | HTTP 403 while screening. No further requests. |
| Entegris | entegris | Reviewed | www.entegris.com | The job opportunities page redirected to Workday. Stopped at the redirect. |
| Epicor Software | epicorsoftware | Reviewed | www.epicor.com | The page links to jobs.epicor.com and Workday. No matched detail on the sampled host. |
| Exelixis | exelixis | Reviewed | www.exelixis.com | The sampled careers page had no matched job links. |
| Faith Technologies | faithtechnologies | Reviewed | www.faithtechinc.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Flowserve | flowserve | Existing | DirectEmployers NLx | Alternate seed already in the ingestion worker. |
| Goodwin Procter | goodwinprocter | Reviewed | www.goodwinlaw.com | The sample applies through LawCruit. No Workday identity match. |
| Great American Insurance Group | gaig | Reviewed | www.greatamericaninsurancegroup.com | Workday reference found. No verified index and employer-hosted job description pair. |
| HonorHealth | honorhealth | Reviewed | www.honorhealth.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Invesco | invesco | Reviewed | careers.invesco.com | Workday reference found. No verified index and employer-hosted job description pair. |
| JLL | jll | Reviewed | www.jll.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Magna International | magna | Reviewed | www.magna.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Nationwide Children's Hospital | nationwidechildrens | Reviewed | www.nationwidechildrens.org | Workday reference found. No verified index and employer-hosted job description pair. |
| Northwell Health | nshs | Reviewed | jobs.northwell.edu | The public search page had no matching job links in its initial HTML. |
| ONEOK | oneok | Existing | DirectEmployers NLx | Alternate seed already in the ingestion worker. |
| Optiv | optiv | Reviewed | www.optiv.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Plains All American | plains | Reviewed | www.plains.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Rochester Institute of Technology | rit | Reviewed | www.rit.edu | Workday reference found. No verified index and employer-hosted job description pair. |
| Ryder | ryder | Existing | DirectEmployers NLx | Alternate seed already in the ingestion worker. |
| Santander | santander | Reviewed | www.santander.com | Workday reference found. No verified index and employer-hosted job description pair. |
| SEI | seic | Reviewed | www.sei.com | The open positions page did not provide a verified listing and detail pair. |
| Shell | shell | Reviewed | www.shell.com | The careers entry page did not establish a job index with matched requisitions. |
| Shelter Insurance | shelterinsurance | Stopped | www.shelterinsurance.com | The original host was unrelated. The replacement careers domain returned HTTP 403. |
| Simons Foundation | simonsfoundation | Reviewed | www.simonsfoundation.org | Workday reference found. No verified index and employer-hosted job description pair. |
| Skadden | skadden | Reviewed | www.skadden.com | The attorney careers section linked to FloRecruit. No matched requisition. |
| SpartanNash | spartannash | Stopped | careers.spartannash.com | The old host redirected to C&S. No proof for a standalone SpartanNash board. |
| Standard Chartered | peopleplus | Reviewed | jobs.standardchartered.com | Public vacancies found. The local requisition numbers were not linked to the Workday board. |
| Starr Companies | starrcompanies | Reviewed | starr.com | Workday reference found. No verified index and employer-hosted job description pair. |
| State of Oregon | oregon | Reviewed | www.oregon.gov | Sampled the state PERS employment page. It links to Workday. Statewide coverage remains unknown. |
| Suffolk University | suffolk | Reviewed | www.suffolk.edu | Workday reference found. No verified index and employer-hosted job description pair. |
| Sunrise Senior Living | sunriseseniorliving | Reviewed | www.sunriseseniorliving.com | Workday reference found. No verified index and employer-hosted job description pair. |
| TD Bank | td | Reviewed | careers.td.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Teleperformance | teleperformance | Reviewed | www.tp.com | The sample did not establish which regional jobs belong to this tenant. |
| Texas Capital Bank | texascapitalbank | Reviewed | texascapitalbank.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Thomson Reuters | thomsonreuters | Reviewed | www.thomsonreuters.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Travelers | travelers | Reviewed | careers.travelers.com | No corresponding detail links appeared in the public search HTML. |
| Trinity Health | trinityhealth | Existing | Phenom | Alternate seed already in the ingestion worker. |
| UMass Global | umassglobal | Reviewed | www.umassglobal.edu | Workday reference found. No verified index and employer-hosted job description pair. |
| UMass Memorial Health | ummh | Reviewed | www.ummhealth.org | Workday reference found. No verified index and employer-hosted job description pair. |
| Unisys | unisys | Reviewed | www.unisys.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Unity | unitytech | Reviewed | unity.com | The public list contained Workday links but no verified employer-hosted description. |
| Unum | unum | Reviewed | www.unumgroup.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Voya Financial | godirect | Reviewed | www.voya.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Western Alliance Bank | westernalliancebank | Reviewed | www.westernalliancebancorporation.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Western Union | westernunion | Reviewed | careers.westernunion.com | A public search page was present but no direct job detail links appeared in its initial HTML. |
| WSFS Bank | wsfsbank | Reviewed | www.wsfsbank.com | Workday reference found. No verified index and employer-hosted job description pair. |
| Youth Villages | youthvillages | Reviewed | youthvillages.org | Workday reference found. No verified index and employer-hosted job description pair. |

## Replay a new sample

Use a public-only HAR export containing the host’s robots response, index and detail responses with embedded bodies. Remove cookies, personal data and authorization headers. Keep recordings outside the repository. The review command reads files locally and prints the matching requisitions. Supply additional HAR paths if the index and details are in separate recordings.

```sh
python scripts/review_employer_har.py snapchat recording.har --since 2026-12-10
```

The reader deliberately ignores cross-host pages and links missing from the captured index. For Snap the index is the public jobs page, not the XML sitemap. Use the first table's employer links for the other indexes. The production worker does not need a browser, an API key or the recording package.
