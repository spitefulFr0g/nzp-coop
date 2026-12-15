# GitHub Issues

Use this repository’s GitHub Issues for issues, specs and Wayfinder maps. Run `gh repo view --json nameWithOwner` from the checkout and match the result to the intended remote before filing.

## Working with issues

- Create an issue with `gh issue create --title "..." --body-file <file>`.
- Read an issue with `gh issue view <number> --json number,title,body,labels,assignees,state,comments`. Find open work with `gh issue list --state open` and filter by label as needed.
- Add a comment with `gh issue comment <number> --body-file <file>`. Edit the description with `gh issue edit <number> --body-file <file>`.
- Use the role strings in [Triage labels](triage-labels.md) when applying or removing triage labels. Use `gh issue edit` with `--add-label` or `--remove-label`.
- Record the resolution in a comment before closing with `gh issue close <number>`.

PRs as a request surface: no.

## Wayfinding operations

1. Create the map issue with the label `wayfinder:map`. Create each ticket as a separate issue with its `wayfinder:<type>` label. Create missing Wayfinder labels before filing.
2. Link each ticket as a sub-issue of the map. With the installed CLI, use `gh api --method POST 'repos/{owner}/{repo}/issues/<map>/sub_issues' -F sub_issue_id=<child-database-id>`. Get the numeric database ID with `gh api 'repos/{owner}/{repo}/issues/<number>' --jq .id`.
3. After creating all referenced issues, add each dependency with `gh api --method POST 'repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by' -F issue_id=<blocker-database-id>`. If the repository lacks support for either relationship, use a task list in the map and a parent reference in each child for membership, or a “Blocked by” line with linked issues for dependencies.
4. To find the frontier, list children with `gh api --paginate 'repos/{owner}/{repo}/issues/<map>/sub_issues'`. In map order, take the first open, unassigned ticket whose blockers are all closed. Check each blocker’s state if the dependency summary is unavailable. Where step 3 fell back, read membership from the map’s task list in order, and blockers from each child’s “Blocked by” issues; each fallback applies on its own.
5. Claim the ticket with `gh issue edit <number> --add-assignee @me`. Resolve it by posting the answer, closing the ticket and adding a link by title with a one-line gist under “Decisions so far” in the map.
