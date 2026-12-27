"""Deterministic C4-PlantUML projections of the catalogue's model graph."""
from collections import defaultdict
import re

from .markdown import WIKILINK_RE

STYLES = '''AddElementTag("planned", $borderStyle=DashedLine(), $legendText="планируется")
AddElementTag("retiring", $bgColor="#8c8c8c", $legendText="выводится")
AddElementTag("unknown", $borderStyle=DottedLine(), $legendText="статус не описан")
AddRelTag("planned", $lineStyle=DashedLine(), $legendText="планируется")
AddRelTag("retiring", $lineColor="#8c8c8c", $textColor="#8c8c8c", $legendText="выводится")
AddRelTag("unknown", $lineStyle=DottedLine(), $legendText="статус не описан")
AddRelTag("implied", $lineColor="#8c8c8c", $textColor="#8c8c8c", $legendText="подразумевается")'''
TAGS = {"планируется": "planned", "выводится": "retiring", "не описано": "unknown"}


def tags(status, described=None):
    names = [TAGS[status]] if status in TAGS else []
    if described == "подразумевается":
        names.append("implied")
    return ', $tags="' + "+".join(names) + '"' if names else ""


def generate(model, titles):
    nodes = {n["key"]: n for n in model["nodes"]}
    if not nodes:
        return {}
    parent = {e["from"]: e["to"] for e in model["edges"] if e["type"] == "c4_parent"}
    active = {k for k, n in nodes.items() if n["status"] != "прекращена" and
              nodes[parent.get(k, k)]["status"] != "прекращена"}
    relations = [e for e in model["edges"] if e["type"] != "c4_parent" and
                 e["from"] in active and e["to"] in active and e["status"] != "прекращена"]

    def label(value):
        value = WIKILINK_RE.sub(lambda m: m[3] or titles.get(m[1], m[1]), value)
        value = re.sub(r"<br\s*/?>|[\r\n]+", " ", value, flags=re.I)
        # C4 preprocesses macro arguments before PlantUML parses the label.
        # Unicode escapes survive both passes, including quotes inside Rel().
        return value.replace("\\", "<U+005C>").replace('"', "<U+0022>")

    def element(k):
        n = nodes[k]
        macro = {"роль": "Person", "контейнер": "Container",
                 "система": "System_Ext" if n["external"] else "System"}[n["type"]]
        tech = ', "' + label(n["technology"]) + '"' if n["type"] == "контейнер" else ""
        return f'{macro}({k}, "{label(n["name"])}"{tech}{tags(n["status"])})'

    def render(title, members, arrows, boundary=None):
        out = ["@startuml", "!pragma layout elk"]
        if not members:
            return "\n".join([*out, f"title {title} — нет элементов для этого вида", "@enduml", ""]).encode()
        out += ["!include <C4/C4_Container>", "' Сгенерировано сервером из модели систем; вручную не правится.",
                "title " + label(title), STYLES, ""]
        for k in sorted(members):
            if k == boundary:
                out.append(f'System_Boundary({k}, "{label(nodes[k]["name"])}") {{')
                out += ["  " + element(c) for c in sorted(members) if parent.get(c) == boundary]
                out.append("}")
            elif not boundary or parent.get(k) != boundary:
                out.append(element(k))
        if arrows:
            out.append("")
        for (src, dst), group in sorted(arrows, key=lambda a: a[1][0]["key"]):
            first = group[0]
            methods = {e.get("method") for e in group}
            method = methods.pop() if len(methods) == 1 else None
            tech = ', "' + label(method) + '"' if method and method != "не описано" else ""
            labels = "; ".join(label(e["label"]) for e in group)
            out.append("' потоки: " + ", ".join(e["key"] for e in group))
            out.append(f'Rel({src}, {dst}, "{labels}"{tech}{tags(first["status"], first.get("described"))})')
        return ("\n".join(out + ["", "SHOW_LEGEND()", "@enduml", ""])).encode()

    def system_arrows(asis=False):
        groups = defaultdict(list)
        for e in relations:
            a, b = e["from"], e["to"]
            src, dst = parent.get(a, a), parent.get(b, b)
            if src == dst:
                continue
            if asis and (e["status"] != "работает" or e.get("described") != "описан" or
                         any(nodes[k]["status"] == "планируется" for k in (a, b, src, dst))):
                continue
            group = e["key"] if e["type"] == "c4_uses" else (e["status"], e["described"])
            groups[src, dst, group].append(e)
        return [((s, d), group) for (s, d, _), group in groups.items()]

    landscape = system_arrows()
    asis = system_arrows(True)
    views = {"landscape.puml": render("Карта систем", active - parent.keys(), landscape),
             "landscape-asis.puml": render("Работающие потоки", {k for pair, _ in asis for k in pair}, asis)}
    for system in sorted(active):
        if nodes[system]["type"] != "система":
            continue
        ctx = [(pair, g) for pair, g in landscape if system in pair]
        members = {k for pair, _ in ctx for k in pair} | {system}
        views[f"ctx-{system}.puml"] = render("Контекст: " + nodes[system]["name"], members, ctx)
        children = {k for k in active if parent.get(k) == system}
        if not children:
            continue
        members = children | {system}
        arrows = []
        for e in relations:
            a, b = e["from"], e["to"]
            if a in children or b in children:
                pair = tuple(k if k in children else parent.get(k, k) for k in (a, b))
                members.update(pair)
                arrows.append((pair, [e]))
        views[f"cnt-{system}.puml"] = render("Контейнеры: " + nodes[system]["name"], members, arrows, system)
    return {"c4/" + name: views[name] for name in sorted(views)}

