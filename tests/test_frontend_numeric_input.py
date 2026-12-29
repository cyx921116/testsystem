from __future__ import annotations

import json
import subprocess
from pathlib import Path


def test_numeric_input_helper_preserves_partial_and_decimal_forms():
    helper = (Path(__file__).resolve().parents[1] / "src/testsystem/frontend/src/lib/numericInput.ts").as_uri()
    script = f"""
import {{ isCompleteNumericText, parseNumericText, formatNumericValue }} from {json.dumps(helper)};
const cases = [
  ['0', false, true, 0],
  ['0.', false, true, 0],
  ['0.05', false, true, 0.05],
  ['1.50', false, true, 1.5],
  ['-0', false, true, -0],
  ['-0.5', false, true, -0.5],
  ['.05', false, true, 0.05],
  ['1e-3', false, true, 0.001],
  ['', false, false, ''],
  ['-', false, false, ''],
  ['.', false, false, ''],
  ['1e-', false, false, ''],
  ['abc', false, false, ''],
  ['1.5', true, false, ''],
  ['-3', true, true, -3],
];
const got = cases.map(([raw, integer, ok, value]) => [
  isCompleteNumericText(raw, integer),
  parseNumericText(raw, integer),
  formatNumericValue(value),
]);
console.log(JSON.stringify({{ ok: got.every((row, i) => row[0] === cases[i][2] && Object.is(row[1], cases[i][3])), got }}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(result.stdout)
    assert payload["ok"], payload["got"]
