#!/usr/bin/env python3
"""Extract a review queue, not a declaration that every row reaches a user."""
import argparse
import ast
import json
import re
import subprocess
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(r"[\u0600-\u06ff]|[A-Za-z]{2,}.*\s+[A-Za-z]{2,}|^[A-Za-z][A-Za-z_0-9 -]{1,}$")
NODE_EXTRACTOR = r"""
const fs = require('node:fs');
const ts = require(require.resolve('typescript', { paths: [process.cwd() + '/frontend'] }));
const out = [];
for (const path of JSON.parse(fs.readFileSync(0,'utf8'))) {
  const file = ts.createSourceFile(path,fs.readFileSync(path,'utf8'),ts.ScriptTarget.Latest,true);
  function visit(node) {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) return;
    if (ts.isJsxText(node) || ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) || ts.isTemplateExpression(node)) {
      const attr = ts.isJsxAttribute(node.parent) && node.parent.name.getText(file);
      if (!attr || /^(alt|aria-label|label|title|placeholder|description|helperText|value)$/.test(attr)) {
        const text = ts.isTemplateExpression(node) ? node.head.text + node.templateSpans.map(span => '{…}' + span.literal.text).join('') : node.text;
        const line = file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1;
        out.push([path,line,ts.isJsxText(node) || attr ? 'visible_candidate' : 'literal_candidate',text]);
      }
      if (ts.isTemplateExpression(node)) return;
    }
    ts.forEachChild(node,visit);
  }
  visit(file);
}
process.stdout.write(JSON.stringify(out));
"""


def repo_name(path):
    return str(path.relative_to(ROOT))


def python_strings(file):
    tree = ast.parse(file.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)
    }
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            if id(child) in docstrings or isinstance(node, ast.JoinedStr):
                continue
            if isinstance(child, ast.JoinedStr):
                text = ''.join(part.value if isinstance(part, ast.Constant) else '{…}' for part in child.values)
            elif isinstance(child, ast.Constant) and isinstance(child.value, str):
                text = child.value
            else:
                continue
            yield repo_name(file), child.lineno, "literal_candidate", text


class HtmlLabels(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.rows, self.path, self.hidden = [], path, None

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self.hidden = tag
        for key, value in attrs:
            if key in {"alt", "aria-label", "title", "placeholder"} and value:
                self.rows.append((self.path, self.getpos()[0], "visible_candidate", value))

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None

    def handle_data(self, data):
        if self.hidden is None:
            self.rows.append((self.path, self.getpos()[0], "visible_candidate", data))


def main(output):
    web = ROOT / "frontend/client"
    static = ROOT / "src/capitalguard/interfaces/api/static"
    telegram = ROOT / "src/capitalguard/interfaces/telegram"
    web_paths = sorted(repo_name(file) for root in (web / "src", ROOT / "frontend/server", ROOT / "frontend/api", static) for file in root.rglob("*")
                       if file.suffix in {".ts", ".tsx", ".js", ".jsx"} and ".test." not in file.name and ".spec." not in file.name)
    rows = json.loads(subprocess.run(["node", "-e", NODE_EXTRACTOR], input=json.dumps(web_paths),
                                     text=True, capture_output=True, check=True, cwd=ROOT).stdout)
    python_paths = sorted({file for root in (
        telegram,
        ROOT / "src/capitalguard/interfaces/api/routers",
        ROOT / "src/capitalguard/infrastructure/notify",
    ) for file in root.rglob("*.py")}) + [
        ROOT / "src/capitalguard/application/services/result_card_service.py",
        ROOT / "src/capitalguard/application/services/chart_levels_card.py",
    ]
    for file in python_paths:
        rows.extend(python_strings(file))
    for file in sorted((*web.glob("*.html"), *static.glob("*.html"))):
        parser = HtmlLabels(repo_name(file))
        parser.feed(file.read_text(encoding="utf-8"))
        rows.extend(parser.rows)
    for file in sorted((web / "src").rglob("*.css")):
        for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            for match in re.finditer(r'''\bcontent:\s*["'](.*?)["']''', line):
                rows.append((repo_name(file), number, "visible_candidate", match[1]))
    counts = Counter()
    distinct = {(path, line, kind, ' '.join(text.split())) for path, line, kind, text in rows
                if text and TOKEN.search(' '.join(text.split()))}
    with output.open("w", encoding="utf-8") as target:
        for path, line, kind, text in sorted(distinct):
            surface = ("core_web_and_mini_app" if path.startswith("src/capitalguard/interfaces/api/") else
                       "telegram_and_cards" if path.endswith(".py") else
                       "react_web_server" if path.startswith(("frontend/server/", "frontend/api/")) else "react_web")
            target.write(json.dumps(dict(surface=surface, path=path, line=line, kind=kind, text=text),
                                    ensure_ascii=False) + "\n")
            counts[surface] += 1
    print(json.dumps(dict(counts), sort_keys=True))


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("output", type=Path)
    main(args.parse_args().output)
