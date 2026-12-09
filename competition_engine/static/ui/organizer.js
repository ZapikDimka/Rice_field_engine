(() => {
  const form = document.getElementById('task-form');
  if (!form) return;

  const rule = form.elements.namedItem('unlock_rule');
  const panels = form.querySelectorAll('[data-for-rule]');
  function showRuleFields() {
    for (const panel of panels) {
      const active = rule.value === panel.dataset.forRule;
      panel.hidden = !active;
      for (const field of panel.querySelectorAll('input, select')) {
        field.disabled = !active;
        field.required = active && (field.name === 'opens_at' || field.name === 'prerequisite_task_id');
      }
    }
  }
  rule.addEventListener('change', showRuleFields);
  window.addEventListener('pageshow', showRuleFields);
  showRuleFields();
})();
