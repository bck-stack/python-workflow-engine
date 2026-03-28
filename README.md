# Custom Business Workflow Engine

A lightweight, configuration-driven automation engine that executes complex multi-step API pipelines without the massive infrastructure overhead of Enterprise tools.

✔ Slashes deployment time by allowing non-developers to define logic purely via YAML
✔ Ensures business continuity with built-in step resilience and automatic real-time error notifications
✔ Eliminates monthly SaaS fees associated with heavy orchestration platforms like Zapier or Make

## Use Cases
- **Internal Automation:** Orchestrate custom API flows between your company's proprietary tools seamlessly.
- **Data Pipelines:** Automatically fetch, transform, and route data without standing up complex Airflow instances.
- **Event Notification Systems:** Trigger complex alert sequences based on specific system conditions easily.

## Project Structure

```
python-workflow-engine/
├── engine.py               # Core engine
├── workflows/
│   └── fetch_and_notify.yaml  # Example workflow
├── requirements.txt
└── .env.example
```

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
```

## Usage

```bash
# Run a workflow by name
python engine.py fetch_and_notify

# Override variables at runtime
python engine.py fetch_and_notify --var api_url=https://api.example.com/data

# Specify custom workflows directory
python engine.py my_workflow --workflows-dir /path/to/workflows
```

## Workflow YAML Format

```yaml
name: My Workflow

variables:
  base_url: "https://api.example.com"

steps:
  - name: fetch_data
    type: http_request
    output_key: response
    config:
      method: GET
      url: "{{ base_url }}/endpoint"
      timeout: 15

  - name: extract_value
    type: transform
    output_key: result
    config:
      mode: extract
      path: response.data.value

  - name: send_alert
    type: notify
    on_failure: continue
    config:
      channel: webhook
      url: "https://hooks.example.com/notify"
      payload:
        message: "Result: {{ result }}"
```

## Step Types

| Type | Description |
|---|---|
| `http_request` | HTTP GET/POST/PUT/DELETE with headers and body |
| `transform` | Extract a key, render a template, or eval an expression |
| `notify` | Send email (`channel: email`) or webhook (`channel: webhook`) |

## Example Output

```
2024-05-15 10:00:01 [INFO] Starting workflow: Fetch API Data and Notify (3 steps)
2024-05-15 10:00:02 [INFO] Step 'fetch_todo' → ctx['todo'] = {'userId': 1, 'id': 1, ...}
2024-05-15 10:00:02 [INFO] Step 'extract_title' → ctx['title'] = delectus aut autem

SUCCESS: Fetch API Data and Notify: 3/3 steps succeeded.
  ✓ fetch_todo (412ms)
  ✓ extract_title (0ms)
  ✓ send_notification (87ms)
```

## Tech Stack

`httpx` · `pyyaml` · `jinja2` · `python-dotenv`

## Screenshot

![Preview](screenshots/preview.png)

