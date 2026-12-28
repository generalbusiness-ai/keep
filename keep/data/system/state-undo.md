---
tags:
  category: system
  context: state
---
# Remove the current edit or one archived version. Keep all other history.
match: sequence
rules:
  - id: result
    do: undo
    with:
      id: "{params.id}"
  - return: done
