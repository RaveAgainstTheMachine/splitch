export type SettingsScopeKind = "cluster" | "router" | "node" | "browser";

export function SettingsSectionHeader({
  title,
  description,
  scope,
  scopeLabel,
  actions
}: {
  title: string;
  description: string;
  scope: SettingsScopeKind;
  scopeLabel: string;
  actions?: React.ReactNode;
}) {
  return (
    <div className="settings-section-head">
      <div className="settings-section-head__meta">
        <div className="settings-section-head__title-row">
          <h3 className="settings-section-head__title">{title}</h3>
          <span className={`settings-scope-badge settings-scope-badge--${scope}`}>
            {scopeLabel}
          </span>
        </div>
        <p className="settings-section-head__desc muted">{description}</p>
      </div>
      {actions && <div className="row-actions row-actions--wrap">{actions}</div>}
    </div>
  );
}
