import subprocess
import sys
import os

# Try different approaches
print("Testing job submission...")
print(f"Python: {sys.version}")
print(f"Python path: {sys.executable}")

# Try direct submission
result = subprocess.run(
    ['/Users/saurabhgarg/github/skypilot/.venv/bin/sky', 'jobs', 'launch', 
     '/Users/saurabhgarg/github/skypilot/bench/job.yaml'],
    input='y\n',
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=300  # 5 min timeout
)

output = result.stdout
print("Job submission output:")
print(output[-500:])  # Last 500 chars
