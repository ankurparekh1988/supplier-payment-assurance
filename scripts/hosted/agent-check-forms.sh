# The agent-check job's only loggable lines, each matched whole (sourced, not run).
# Codes and counts only: a line with any other field, code or format is never kept or shown.
refusals='actor_revoked|run_not_owned|run_not_started|run_deadline|case_not_visible|case_closed|case_changed|evidence_not_current|provenance|class_mismatch|tool_failed|tool_unknown|args_invalid|tool_limit|out_of_scope|row_limit|byte_limit|untrusted_limit'
check_codes="subject,qualify,reads,members,scope,base_tables,functions,views_unset,views_auditor,views_other_tenant"
check_counts="case_ref=[0-9a-f]{16} revision=[0-9]+ members=[0-9]+ flags=[0-9]+ distinct_names=[0-9]+ plain_names=[01] longest_name_bytes=[0-9]+"
check_ok="agent_check result=ok codes=$check_codes $check_counts"
failed="subject_count candidates=[0-9]+|subject_mismatch|(qualify|reads)_($refusals)|reads_case"
failed+="|members|scope|base_tables|functions|views_unset|views_auditor|views_other_tenant"
failed+="|window|setup|view_read|foreign_fixture"
check_fail="agent_check result=fail codes=($failed)"
check_refusal='agent_check\.no_subject'
check_crash='outbox\.job_failed command=agent-check error=[A-Za-z]+( sqlstate=[0-9A-Z]{5})? where=[a-z_.:-]+'
check_line="^($check_ok|$check_fail|$check_refusal|$check_crash)$"
