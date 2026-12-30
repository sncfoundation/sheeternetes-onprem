"""The .ods backend: what LibreOffice Calc sees when it opens a workbook the apiserver wrote."""
import os, sys, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
pytest.importorskip("odf")
import openpyxl
import storage


def test_numbers_are_numbers_in_calc(tmp_path):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Deployments"
    ws.append(["name", "replicas", "schedulable"])
    ws.append(["web", 3, True])
    path = str(tmp_path / "cluster.ods")
    storage.save(wb, path)
    content = zipfile.ZipFile(path).read("content.xml").decode()
    assert 'office:value-type="float" office:value="3"' in content     # a number Calc can count with
    assert 'office:value-type="string"' in content                     # names and booleans stay text
    back = storage.load(path)
    assert [c.value for c in back["Deployments"][2]] == ["web", 3, "True"]   # still a number when read back
    storage.save(back, path)                                            # a second round trip keeps it
    assert 'office:value-type="float" office:value="3"' in zipfile.ZipFile(path).read("content.xml").decode()
