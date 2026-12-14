import { existsSync } from "node:fs";
import { resolve } from "node:path";

const interpreter = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";

export const python =
  process.env.WORKBENCH_TEST_PYTHON ||
  [resolve("..", interpreter), resolve("../../..", interpreter)].find(existsSync) ||
  "python";
