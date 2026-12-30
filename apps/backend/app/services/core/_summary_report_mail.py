"""A summary report as it is mailed, and as the pages, the API and MCP show it."""

from app.core import report_words as words
from app.notifications.email_templates import render_email
from app.schemas.summary_report_schema import ReportContent, SummaryReportText


def written(content: ReportContent) -> SummaryReportText:
    """The mail that says it."""
    zone = content.time_zone
    return SummaryReportText(
        subject=words.subject(content),
        text=words.as_text(content),
        html=render_email(
            "summary_report.html",
            content=content,
            since=words.moment(content.since, zone),
            made_at=words.moment(content.made_at, zone),
            states=words.state_line(content),
            overall=words.did(content.overall),
            overall_before=(
                words.did(content.overall_before)
                if content.overall_before is not None
                else None
            ),
            checks=[
                {
                    "name": check.name,
                    "state": words.STATE_WORDS[check.state],
                    "colour": words.STATE_COLOURS[check.state],
                    "period": words.did(check.period),
                    "before": (
                        words.did(check.before)
                        if check.before is not None and check.before != check.period
                        else None
                    ),
                }
                for check in content.checks
            ],
            left_out=words.left_out(content),
            not_known=words.not_known(content),
        ),
        content=content,
    )
