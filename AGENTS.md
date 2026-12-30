# Assessment Workspace Rules

- **Automatic Prompt Logging**: All user prompts, interactive Q&A choices, and visible assistant responses in this workspace (`d:\titan_ai_assessment`) are automatically appended to `prompt-log.md` by `.agents/hooks.json` (`PreInvocation` and `Stop` hooks running `.agents/log_prompts.py`).
- **Do Not Double-Log or Overwrite**: Do **not** manually overwrite, truncate, delete, or append duplicate conversation entries to `prompt-log.md`. Leave it managed by the hook script.
- **Assessment Window Discipline**:
  - Keep all `git init`, commits, and pushes strictly within the allotted timed assessment window.
  - Ensure `prompt-log.md` (along with your solution) is committed and pushed to your public GitHub repository before the deadline.
