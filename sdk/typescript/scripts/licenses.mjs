import { existsSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const approved = new Set([
  "(MIT AND CC-BY-3.0)",
  "(MIT OR CC0-1.0)",
  "Apache-2.0",
  "BSD-2-Clause",
  "BSD-3-Clause",
  "CC-BY-3.0",
  "CC0-1.0",
  "ISC",
  "MIT",
  "Python-2.0",
]);

function isDirectory(path) {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

// The licence field is a string, an object with a type, or a list of either.
function licenseOf(pkg) {
  const value = pkg.license ?? pkg.licenses;
  const one = (entry) =>
    typeof entry === "string" ? entry : (entry?.type ?? entry?.name ?? "");
  if (Array.isArray(value)) {
    const names = value.map(one).filter(Boolean);
    return names.length > 1 ? `(${names.join(" OR ")})` : (names[0] ?? "");
  }
  return one(value);
}

// Repository as an https URL with no "git+" prefix and no ".git" suffix.
function repositoryOf(pkg) {
  let url = typeof pkg.repository === "string" ? pkg.repository : pkg.repository?.url;
  if (!url) return undefined;
  const shortcut = /^(?:github:)?([\w.-]+\/[\w.-]+)$/.exec(url);
  if (shortcut) url = `https://github.com/${shortcut[1]}`;
  url = url
    .replace(/^git\+/, "")
    .replace(/^git:\/\//, "https://")
    .replace(/^(?:ssh|http):\/\/(?:git@)?/, "https://")
    .replace(/^git@([^:]+):/, "https://$1/")
    .replace(/\.git$/, "");
  return url;
}

// A licence file wins. A README is the fallback when the package has none.
function licenseFileOf(dir) {
  const files = readdirSync(dir)
    .filter((name) => statSync(join(dir, name)).isFile())
    .sort();
  const licence = files.find((name) => /^(licen[sc]e|copying)/i.test(name));
  const readme = files.find((name) => /^readme/i.test(name));
  const found = licence ?? readme;
  return found ? relative(root, join(dir, found)) : undefined;
}

function* packageDirs(modulesDir) {
  for (const entry of readdirSync(modulesDir).sort()) {
    if (entry.startsWith(".")) continue;
    const entryPath = join(modulesDir, entry);
    if (!isDirectory(entryPath)) continue;
    const candidates = entry.startsWith("@")
      ? readdirSync(entryPath).sort().map((name) => join(entryPath, name))
      : [entryPath];
    for (const dir of candidates) {
      if (!existsSync(join(dir, "package.json"))) continue;
      yield dir;
      const nested = join(dir, "node_modules");
      if (isDirectory(nested)) yield* packageDirs(nested);
    }
  }
}

const modulesDir = join(root, "node_modules");
if (!isDirectory(modulesDir)) {
  throw new Error("node_modules is missing. Run npm install first.");
}

const inventory = {};
for (const dir of packageDirs(modulesDir)) {
  const pkg = JSON.parse(readFileSync(join(dir, "package.json"), "utf8"));
  const key = `${pkg.name}@${pkg.version}`;
  if (pkg.name === "leashbyte" || key in inventory) continue;
  const licenses = licenseOf(pkg);
  if (!approved.has(licenses)) {
    throw new Error(`Unapproved licence for ${key}: ${licenses || "missing"}`);
  }
  const repository = repositoryOf(pkg);
  const licenseFile = licenseFileOf(dir);
  inventory[key] = {
    licenses,
    ...(repository ? { repository } : {}),
    ...(licenseFile ? { licenseFile } : {}),
  };
}

const sanitized = Object.fromEntries(
  Object.entries(inventory).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)),
);
writeFileSync(
  resolve(root, "THIRD_PARTY_LICENSES.json"),
  `${JSON.stringify(sanitized, null, 2)}\n`,
);
console.log(`Checked ${Object.keys(sanitized).length} JavaScript packages.`);
