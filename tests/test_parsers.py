"""Each list parser on a small sample in the official format (invented entries)."""

from screening.lists import ee_vm, eu_fsf, lt_fntt, lv_fiu, ofac_sdn

EU = """<?xml version="1.0" encoding="UTF-8"?>
<export xmlns="http://eu.europa.ec/fpi/fsd/export">
 <sanctionEntity euReferenceNumber="EU.1.1" logicalId="7" designationDate="2022-03-01">
  <regulation programme="UKR" numberTitle="2022/1 (OJ L1)"><publicationUrl>https://eur-lex.europa.eu/x</publicationUrl></regulation>
  <subjectType code="enterprise"/>
  <nameAlias wholeName="OOO Example Plant"/><nameAlias wholeName="ООО Пример"/>
  <identification number="1027700000001" identificationTypeCode="regnumber" identificationTypeDescription="Registration Number" countryIso2Code="RU"/>
  <address countryIso2Code="RU"/>
 </sanctionEntity>
</export>"""

FNTT = """<table><tr><td>No</td><td>Name</td><td>Code</td><td>Assets</td><td>Person</td><td>Regulation</td></tr>
<tr><td>1.</td><td>UAB &bdquo;Example Baltic&ldquo; (untill 2024-01-01 &ndash; UAB &bdquo;Old Example&ldquo;)</td><td>300000009</td><td>Funds<br/>Shares</td><td>Ivan EXAMPLEV</td><td>Council Regulation (EU) 2022/1</td></tr></table>"""

LV = """<?xml version="1.0" encoding="UTF-8"?><LVlist><Entity><Id>4</Id><Type>FP</Type><Link>https://likumi.lv/ta/id/1</Link>
<ListedOn>2026-09-22</ListedOn><Program>KRIEVIJA</Program><Name><WholeName>Ivans Examplevs</WholeName></Name>
<Alias><AliasWholeName>Ivan Examplev</AliasWholeName></Alias><Birth><BirthDate>1964-04-21</BirthDate></Birth></Entity></LVlist>"""

EE = """<html><body><article><p>Intro text.</p><p>1. Ivan EXAMPLEV</p><p>2. Anna EXAMPLOVA (also Examplova ANNA)</p></article></body></html>"""

SDN = '''36,"EXAMPLEV, Ivan Petrovich","individual","RUSSIA-EO14024",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"DOB 21 Apr 1964; Tax ID No. 7700000001 (Russia)."
37,"EXAMPLE SHIPPING LLC",-0- ,"IRAN] [SDGT",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"Registration Number 12345678 (Iran)."'''
ALT = '36,1,"aka","EKZAMPLEV, Ivan",-0- '
ADD = '37,1,-0- ,"Tehran","Iran",-0- '


def test_eu(tmp_path):
    (tmp_path / "list.xml").write_text(EU, encoding="utf-8")
    [r] = list(eu_fsf.parse(tmp_path / "list.xml"))
    assert r.entity_type == "company" and r.names == ["OOO Example Plant", "ООО Пример"]
    assert r.identifiers == ["1027700000001"] and r.programme == "UKR" and r.link.startswith("https://eur-lex")


def test_fntt_keeps_former_name_and_code():
    [r] = lt_fntt.parse(FNTT)
    assert r.names == ["UAB „Example Baltic“", "UAB „Old Example“"] and r.identifiers == ["300000009"]
    assert r.controlled_by == ["Ivan EXAMPLEV"]


def test_lv(tmp_path):
    (tmp_path / "list.xml").write_text(LV, encoding="utf-8")
    [r] = lv_fiu.parse(tmp_path / "list.xml")
    assert r.entity_type == "person" and r.names == ["Ivans Examplevs", "Ivan Examplev"] and r.birth_dates == ["1964-04-21"]


def test_ee_reads_aliases():
    records = ee_vm.parse(EE)
    assert [r.names for r in records] == [["Ivan EXAMPLEV"], ["Anna EXAMPLOVA", "Examplova ANNA"]]


def test_ofac_reorders_person_names_and_reads_ids(tmp_path):
    for name, text in (("sdn.csv", SDN), ("alt.csv", ALT), ("add.csv", ADD)):
        (tmp_path / name).write_text(text + "\n", encoding="utf-8")
    person, company = ofac_sdn.parse(tmp_path)
    assert "Ivan Petrovich EXAMPLEV" in person.names and "Ivan EKZAMPLEV" in person.names
    assert person.birth_dates == ["1964-04-21"] and person.identifiers == ["7700000001"]
    assert company.entity_type == "company" and company.identifiers == ["12345678"]
    assert company.programme == "IRAN, SDGT" and company.address_countries == ["Iran"] and company.countries == []
