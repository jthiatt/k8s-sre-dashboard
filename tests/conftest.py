import os

os.environ["SPLUNK_API_TOKEN"] = "abc123\n"  # as `echo token > file` writes it; status must strip it
os.environ.setdefault("DEMO", "1")  # every test runs against the seeded demo source unless it patches kube.get
