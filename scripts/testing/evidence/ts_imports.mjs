// Lists import specifiers of TS/JS files using the repo's own TypeScript (no new dependency).
// usage: node ts_imports.mjs <path-to-typescript/lib/typescript.js>   (stdin: JSON array of absolute file paths)
// output per file: { specs: [...static imports + literal vi/jest.mock paths], dynamic: [line of non-literal import()/require()] }
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
const require = createRequire(import.meta.url);
const ts = require(process.argv[2]);
const files = JSON.parse(readFileSync(0, "utf8"));
const MOCKS = new Set(["mock", "doMock", "importActual", "importMock", "unmock"]);
const isLit = (n) => n && (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n));
const out = {};
for (const f of files) {
  try {
    const text = readFileSync(f, "utf8");
    const specs = new Set(ts.preProcessFile(text, true, true).importedFiles.map((i) => i.fileName));
    const dynamic = [];
    const sf = ts.createSourceFile(f, text, ts.ScriptTarget.Latest, true);
    const visit = (n) => {
      if (ts.isCallExpression(n)) {
        const e = n.expression, a = n.arguments[0];
        const isImport = e.kind === ts.SyntaxKind.ImportKeyword;
        const isReq = ts.isIdentifier(e) && e.text === "require";
        if ((isImport || isReq) && !isLit(a)) dynamic.push(sf.getLineAndCharacterOfPosition(n.getStart()).line + 1);
        if (ts.isPropertyAccessExpression(e) && ["vi", "jest"].includes(e.expression.getText()) && MOCKS.has(e.name.text)) {
          if (isLit(a)) specs.add(a.text); else dynamic.push(sf.getLineAndCharacterOfPosition(n.getStart()).line + 1);
        }
      }
      ts.forEachChild(n, visit);
    };
    visit(sf);
    out[f] = { specs: [...specs], dynamic };
  } catch (e) {
    out[f] = null;
  }
}
process.stdout.write(JSON.stringify(out));
