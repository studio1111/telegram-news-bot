from pathlib import Path


def test_news_workflow_uses_hourly_schedule_and_safe_state_push():
    workflow = Path(__file__).parents[1].joinpath(".github", "workflows", "news.yml").read_text()

    assert 'cron: "8 * * * *"' in workflow
    assert "queue: max" in workflow
    assert "--status completed" in workflow
    assert "\n  push:" in workflow
    assert '"app/**"' in workflow
    assert (
        'git remote set-url origin "https://x-access-token:${{ github.token }}@github.com/${{ github.repository }}.git"'
        in workflow
    )
    assert (
        'git push "https://x-access-token:${{ github.token }}@${{ github.server_url }}/${{ github.repository }}.git" HEAD:bot-state'
        not in workflow
    )


def test_state_persistence_skips_cleanly_when_publish_has_no_state_artifact():
    workflow = Path(__file__).parents[1].joinpath(".github", "workflows", "news.yml").read_text()
    assert "continue-on-error: true" in workflow
    assert "if: hashFiles('state/state.json') == ''" in workflow



def test_news_workflow_uses_hourly_schedule_and_75_minute_timeout():
    workflow = Path(__file__).parents[1].joinpath(".github", "workflows", "news.yml").read_text()
    assert 'cron: "8 * * * *"' in workflow
    assert "timeout-minutes: 75" in workflow
    assert 'NEWS_WINDOW_MINUTES: "90"' in workflow



def test_readme_documents_watchdog_hourly_schedule_and_unbounded_candidate_collection():
    readme = Path(__file__).parents[1].joinpath("README.md").read_text(encoding="utf-8")
    assert "هر ساعت در دقیقهٔ ۸" in readme
    assert "هر ۱۵ دقیقه زمان آخرین اجرا را بررسی می‌کند" in readme
    assert "سقف تعداد در هر اجرا تعیین نشده" in readme
    assert "هر ۳۰ دقیقه (دقیقه‌های ۸ و ۳۸)" not in readme


def test_watchdog_recovers_stale_publisher_runs():
    workflow = Path(__file__).parents[1].joinpath(".github", "workflows", "watchdog.yml").read_text()
    assert 'cron: "*/15 * * * *"' in workflow
    assert 'workflows: ["News Bot"]' in workflow
    assert "types: [completed]" in workflow
    assert "PUBLISHER_EVENT" in workflow
    assert "actions: write" in workflow
    assert "gh workflow run news.yml" in workflow
    assert "threshold_seconds=5400" in workflow
    assert "threshold_seconds=1800" in workflow
    assert "avoiding an automatic retry loop" in workflow
