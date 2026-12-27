"""Сверка цитат замечаний с материалами конкретной попытки result_verify."""
import json

from .wikiro import page_key, read_location


class VerifyEvidence:
    def __init__(self, package, reads):
        self.texts = {"task_card": package["task_card"]}
        for item in package["result_files"]:
            self.texts["result:" + item["relative_name"]] = item["text"]
        for item in package.get("scripts", []):
            self.texts["script:" + item["path"]] = item["text"]
        for item in package.get("web_records", []):
            self.texts["web:" + item["record_id"]] = item["answer"]
        for item in package["calculations"]:
            if "calculation_id" in item:
                self.texts["calc:" + item["calculation_id"]] = json.dumps(item, ensure_ascii=False)
        self.versions = {}
        for item in package["basis_references"]:
            if item.get("kind") == "wiki":
                self.versions.setdefault(page_key(item["ref"]), set()).add(item.get("sha256"))
        self.reads = reads

    def check(self, finding):
        ref, quote = finding["basis_ref"], finding["excerpt"]
        if not quote.strip():
            return {"excerpt_check": "not_given"}
        if ref in self.texts:
            found = quote in (self.texts[ref] or "")
            return {"excerpt_check": "found" if found else "not_found"}
        if not ref.startswith("wiki/"):
            return {"excerpt_check": "not_found"}
        page = page_key(ref)
        expected = self.versions.get(page)
        uncertain = None
        version_mismatch = False
        for read in self.reads:
            if read["page"] != page or quote not in read["text"]:
                continue
            if expected is not None and expected != {read["sha256"]}:
                version_mismatch = True
                continue
            if read["delivered"] is True:
                return self._match(finding, read)
            uncertain = read
        if uncertain:
            return self._match(finding, uncertain)
        if version_mismatch:
            return {"excerpt_check": "not_found",
                    "excerpt_note": "Выдержка найдена только в другой версии страницы."}
        return {"excerpt_check": "not_found"}

    @staticmethod
    def _match(finding, read):
        where = read_location(read)
        match = {"excerpt_check": "found_in_read",
                 "location": {"result": finding["location"], "read": where}}
        if read["delivered"] is not True:
            match["excerpt_note"] = "Совпадение в выдаче сервера; доставка модели не подтверждена."
        return match

    def unchecked_wiki(self):
        for page, expected in self.versions.items():
            observed = [r for r in self.reads if r["page"] == page]
            matching = [r for r in observed if expected == {r["sha256"]}]
            if any(r["delivered"] is True for r in matching):
                continue
            if matching:
                reason = "доставка фрагмента модели не подтверждена"
            elif observed:
                reason = "версия прочитанного фрагмента отличается от версии основания"
            else:
                reason = "нет прочитанного фрагмента зарегистрированной версии"
            yield f"{page}: {reason}"
