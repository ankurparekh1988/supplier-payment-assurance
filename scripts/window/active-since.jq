# When the window's current active period began (UTC): the earliest last change among what
# activation switches on, the API with ingress and the jobs with a non-manual trigger. Input
# (jq -n): --slurpfile api <containerapp show> --slurpfile jobs <containerapp job list>.
# Prints nothing when nothing is active; a missing or non-UTC time is an error, never a guess.
def utc:
  if type == "string"
    and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]+)?(Z|\\+00:00)$")
  then sub("\\.[0-9]+"; "") | sub("\\+00:00$"; "Z") | fromdateiso8601
  else error("unreadable change time") end;
[ ($api[0] | select(.properties.configuration.ingress != null)),
  ($jobs[0][] | select(.properties.configuration.triggerType != "Manual")) ]
| map(.systemData.lastModifiedAt | utc)
| if length == 0 then empty else min | todate end
