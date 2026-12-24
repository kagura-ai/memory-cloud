"use client";

/**
 * Settings page (/profile)
 *
 * User profile management, theme settings, and preferences
 * Issue #672: UI Polish & Design Enhancement - Phase 2
 * Issue #223: i18n support
 */

import { useState, useEffect } from "react";
import { useTranslations } from "next-intl";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useAuth } from "@/contexts/AuthContext";
import { useLocale, type Locale } from "@/i18n";
import { useToast } from "@/hooks/use-toast";
import { useConsumeSearchParams } from "@/hooks/useConsumeSearchParams";
import { User, Moon, Sun, Save, RefreshCw } from "lucide-react";
import { timezoneOptions } from "@/lib/utils/datetime";
import { apiClient, ApiError } from "@/lib/api/base";
import { PageContainer } from "@/components/common/PageContainer";
import { PageHeader } from "@/components/common/PageHeader";
import { PageSectionNavigation } from "@/components/common/PageSectionNavigation";
import ConnectedAccounts from "@/components/auth/ConnectedAccounts";
import LinkedAccounts from "@/components/auth/LinkedAccounts";
import PasskeySettings from "@/components/auth/PasskeySettings";
import { usePasswordSetup } from "@/hooks/usePasswordSetup";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { isSystemAdmin } from "@/lib/auth/rbac";
import { PreferencesRefreshError, saveUserPreferences } from "@/lib/auth/saveUserPreferences";
import PasswordSettings from "@/components/auth/PasswordSettings";
import { MfaSettings } from "@/components/auth/MfaSettings";
import { RecentSignIns } from "@/components/auth/RecentSignIns";
import { DeleteAccountSection } from "@/components/account/DeleteAccountSection";
import { AnnouncementEmailSettings } from "@/components/account/AnnouncementEmailSettings";
import { McpNoticeSettings } from "@/components/account/McpNoticeSettings";
import { WorkspaceManagementLink } from "@/components/account/WorkspaceManagementLink";
import { ReferralCodeSettings } from "@/components/referrals/ReferralCodeSettings";
import {
  getSignInMethodLabel,
  getProviderName,
  getRefreshProviderName,
} from "./signInLabels";

// #3139: a value the user cannot change (or is not editing) reads as text,
// not as a greyed-out disabled control. Kept as an <Input readOnly> so the
// label still names it and it stays selectable.
const READ_ONLY_FIELD =
  "h-auto border-transparent bg-transparent px-0 py-0 shadow-none";

const sections = [
  ["profile-info", "info"],
  ["profile-sign-in", "signIn"],
  ["profile-linked-accounts", "linkedAccounts"],
  ["profile-password", "password"],
  ["profile-sign-ins", "recentSignIns"],
  ["profile-appearance", "appearance"],
  ["profile-emails", "emails"],
  ["profile-mcp-notices", "mcpNotices"],
  ["profile-workspaces", "workspaces"],
  ["profile-referral", "referral"],
  // Account deletion stays at the bottom of the page (#profile-deletion) but has no
  // entry here: the section links are for settings people come back to.
] as const;

export default function ProfilePage() {
  const t = useTranslations("profile");
  const tCommon = useTranslations("common");
  const { user, refetchUser } = useAuth();
  // #2767: the System Administrator field only where the role grants something.
  const systemFeatures = useSystemFeatures();
  const showWorkspaces = systemFeatures?.workspace_slots === true;
  const referralsEnabled = systemFeatures?.referrals === true;
  const passwordSetup = usePasswordSetup(user?.id);
  const { toast } = useToast();
  const [isEditMode, setIsEditMode] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  // #1678: bumped when Connected Accounts unlinks a provider, so the Password
  // section re-reads how many sign-in methods would remain.
  const [hasPasskey, setHasPasskey] = useState(false);
  // #2761: the Emails card hides itself while the deployment does not offer
  // announcement emails (and the setting is off); its link and its section
  // landmark go with it, and nothing shows before the card is known to show.
  const [showEmails, setShowEmails] = useState(false);
  // #2762: the same for the Notices in AI tools card (its own offer flag).
  const [showMcpNotices, setShowMcpNotices] = useState(false);
  // #3310: likewise while the user can still enter a referral code.
  const [showReferral, setShowReferral] = useState(false);
  const [providersVersion, setProvidersVersion] = useState(0);
  // #1751: the linked OAuth providers, for the Sign-in method field and the
  // refresh-from-IdP block, tagged with the user they were read for. Until
  // they load for the current user (or when the fetch fails) the helpers fall
  // back to the `auth_provider` pointer.
  const [providersState, setProvidersState] = useState<{
    userId: string;
    providers: string[];
  } | null>(null);
  const userId = user?.id;
  const linkedProviders =
    providersState && providersState.userId === userId
      ? providersState.providers
      : null;

  useEffect(() => {
    if (!userId) return;
    let cancelled = false;
    // A refetch means the list may be stale (e.g. after an unlink): drop it
    // so the refresh block stays hidden until the new list arrives.
    setProvidersState(null);
    apiClient
      .get<{ providers?: { provider: string }[] }>(
        "/api/v1/me/account/providers",
      )
      .then((data) => {
        if (!cancelled) {
          setProvidersState({
            userId,
            providers: (data.providers ?? []).map((p) => p.provider),
          });
        }
      })
      .catch(() => {
        // Drop a list that may be stale (e.g. read before an unlink) and fall
        // back to auth_provider; Connected accounts shows the load error.
        if (!cancelled) setProvidersState(null);
      });
    return () => {
      cancelled = true;
    };
  }, [userId, providersVersion]);

  // Wait for useAuth() to finish its initial /auth/me fetch before
  // surfacing the refreshed=1 / error=refresh_* toast (enabled: !!user).
  // If the consume ran on the first render (where user is still null), the
  // toast would say "Profile refreshed from IdP" instead of "from Google" /
  // "from GitHub". The hook handles the params exactly once and strips them
  // via router.replace (#1382).
  useConsumeSearchParams(
    (params) => {
      const refreshed = params.get("refreshed");
      const linked = params.get("linked");
      const errorCode = params.get("error");
      const isRefreshParam =
        refreshed === "1" || !!errorCode?.startsWith("refresh_");
      // Link outcomes from the link-mode callback (_maybe_link_redirect, #517).
      const isLinkParam =
        linked === "1" ||
        errorCode === "link_failed" ||
        errorCode === "provider_already_linked";
      if (!isRefreshParam && !isLinkParam) return false;

      const provider =
        getProviderName(user ?? {}, t) ?? t("signInProviderFallback");

      if (refreshed === "1") {
        toast({
          title: t("refreshFromIdPSuccess", { provider }),
          description: t("refreshFromIdPSuccessDesc"),
        });
        refetchUser();
      } else if (errorCode?.startsWith("refresh_")) {
        // Wire-format contract with backend's _maybe_refresh_redirect:
        // any code not in this map falls through to the generic message.
        const errorMessageKey: Record<string, string> = {
          refresh_user_mismatch: "refreshFromIdPErrorMismatch",
          refresh_state_expired: "refreshFromIdPErrorExpired",
        };
        const messageKey =
          errorMessageKey[errorCode] ?? "refreshFromIdPErrorGeneric";
        toast({
          title: tCommon("error"),
          description: t(messageKey, { provider }),
          variant: "destructive",
        });
      } else if (linked === "1") {
        toast({ title: t("linkSuccess") });
        refetchUser();
      } else if (errorCode === "link_failed") {
        toast({
          title: tCommon("error"),
          description: t("linkFailed"),
          variant: "destructive",
        });
      } else {
        // Group check above guarantees this is provider_already_linked.
        toast({
          title: tCommon("error"),
          description: t("linkAlreadyLinked"),
          variant: "destructive",
        });
      }
      return true;
    },
    { enabled: !!user, cleanUrl: "/profile" },
  );

  const handleRefreshFromIdP = async () => {
    const provider = getRefreshProviderName(user ?? {}, t, linkedProviders);
    if (!provider) return; // Defensive: button is hidden in this state
    setIsRefreshing(true);
    try {
      const data = await apiClient.post<{
        authorization_url: string;
        state: string;
      }>("/api/v1/me/refresh-oauth", {});
      // Browser-level navigation: OAuth flow expects a full redirect.
      window.location.href = data.authorization_url;
    } catch (error) {
      setIsRefreshing(false);
      const messageKey =
        error instanceof ApiError && error.status === 429
          ? "refreshFromIdPErrorRateLimited"
          : "refreshFromIdPErrorGeneric";
      toast({
        title: tCommon("error"),
        description: t(messageKey, { provider }),
        variant: "destructive",
      });
    }
  };

  const [isDarkMode, setIsDarkMode] = useState(() => {
    if (typeof window !== "undefined") {
      return (
        localStorage.getItem("theme") === "dark" ||
        document.documentElement.classList.contains("dark")
      );
    }
    return false;
  });

  // Profile form state. ``email`` is intentionally derived directly from
  // ``user?.email`` (no local state) so a successful refresh + refetchUser()
  // updates the displayed value without an extra setEmail step. ``name``
  // and ``timezone`` are local state because the form lets the operator
  // edit them; we sync from ``user`` on change so an edit cancellation
  // restores the latest server-side value.
  const [name, setName] = useState(user?.name || "");
  const email = user?.email || "";
  const [timezone, setTimezone] = useState(user?.timezone || "UTC");
  const [locale, setLocale] = useState(user?.locale || "en");
  // i18n provider's locale setter (localStorage + context) — distinct from the
  // local form state `setLocale` above. Saving the profile must drive this so
  // the running UI actually switches language, not just the backend record.
  const { setLocale: applyUiLocale } = useLocale();

  useEffect(() => {
    if (user) {
      setName(user.name || "");
      setTimezone(user.timezone || "UTC");
      setLocale(user.locale || "en");
    }
  }, [user]);

  const handleSaveProfile = async () => {
    try {
      await saveUserPreferences(
        { name, timezone, locale: locale as Locale }, refetchUser, applyUiLocale,
      );

      toast({
        title: t("profileUpdated"),
        description: t("profileUpdatedDesc"),
      });
      setIsEditMode(false);
    } catch (error) {
      if (error instanceof PreferencesRefreshError) {
        // The PUT succeeded; only the refresh failed. Say so, and leave the
        // UI language alone so the layout does not switch it back (#2712).
        toast({
          title: t("profileUpdated"),
          description: t("profileSavedNotRefreshed"),
        });
        setIsEditMode(false);
        return;
      }
      toast({
        title: tCommon("error"),
        description: t("failedToUpdateProfile"),
        variant: "destructive",
      });
    }
  };

  const handleToggleDarkMode = () => {
    const newMode = !isDarkMode;
    setIsDarkMode(newMode);

    // Toggle dark mode class on document
    if (newMode) {
      document.documentElement.classList.add("dark");
      localStorage.setItem("theme", "dark");
    } else {
      document.documentElement.classList.remove("dark");
      localStorage.setItem("theme", "light");
    }

    toast({
      title: t("themeUpdated"),
      description: newMode ? t("themeUpdatedDark") : t("themeUpdatedLight"),
    });
  };

  return (
    <PageContainer>
      <PageHeader title={t("title")} description={t("subtitle")} />

      <PageSectionNavigation
        label={t("sections.label")}
        sections={sections
          .filter(([id]) => id !== "profile-emails" || showEmails)
          .filter(([id]) => id !== "profile-mcp-notices" || showMcpNotices)
          .filter(([id]) => id !== "profile-workspaces" || showWorkspaces)
          .filter(([id]) => id !== "profile-referral" || (referralsEnabled && showReferral))
          .map(([id, key]) => ({ id, label: t(`sections.${key}`) }))}
      />

      {/* Profile Information */}
      <Card id="profile-info" tabIndex={-1} aria-label={t("sections.info")} className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <User className="h-5 w-5" />
              {t("profileInfo")}
            </div>
            {!isEditMode && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setIsEditMode(true)}
              >
                {tCommon("edit")}
              </Button>
            )}
          </CardTitle>
          <CardDescription>{t("profileInfoDesc")}</CardDescription>
        </CardHeader>
        <CardContent className="max-w-xl space-y-4">
          {user && (
            <>
              <div className="space-y-2">
                <Label htmlFor="name">{t("fullName")}</Label>
                <Input
                  id="name"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  readOnly={!isEditMode}
                  className={isEditMode ? undefined : READ_ONLY_FIELD}
                  placeholder={t("fullNamePlaceholder")}
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="email">{t("emailAddress")}</Label>
                <Input
                  id="email"
                  type="email"
                  value={email}
                  readOnly
                  className={READ_ONLY_FIELD}
                />
                <p className="text-xs text-slate-500">
                  {t("emailCannotBeChanged")}
                </p>
              </div>

              {/* Issue #514: read-only sign-in method display */}
              <div className="space-y-2">
                <Label htmlFor="sign-in-method">{t("signInMethod")}</Label>
                <Input
                  id="sign-in-method"
                  value={getSignInMethodLabel(user, t, linkedProviders)}
                  readOnly
                  className={READ_ONLY_FIELD}
                />
                <p className="text-xs text-slate-500">
                  {t("signInMethodDesc")}
                </p>
              </div>

              {/* Issue #515: manual IdP refresh — only visible to OAuth
                  users whose recorded provider is in the loaded linked
                  providers (#1751) — hidden while they load or if they
                  cannot be read. POST /me/refresh-oauth refreshes from
                  `auth_provider`, so a provider linked later (link never
                  sets it) gets no block. Password users and pre-#361
                  null-provider users see nothing. */}
              {(() => {
                const refreshProvider = getRefreshProviderName(
                  user,
                  t,
                  linkedProviders,
                );
                if (!refreshProvider) return null;
                return (
                  <div className="space-y-2 rounded-md border border-slate-200 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900/30 p-3">
                    {/* Use a <p> rather than <Label> here — the section
                        heading is not the accessible name of any specific
                        form control; the button below has its own visible
                        text. <Label> without htmlFor renders an unbound
                        <label> element which screen readers report as
                        invalid. */}
                    <p className="text-sm font-medium leading-none">
                      {t("refreshFromIdP", { provider: refreshProvider })}
                    </p>
                    <p className="text-xs text-slate-500">
                      {t("refreshFromIdPDesc", { provider: refreshProvider })}
                    </p>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={handleRefreshFromIdP}
                      disabled={isRefreshing}
                    >
                      <RefreshCw
                        className={`h-4 w-4 mr-2 ${isRefreshing ? "animate-spin" : ""}`}
                      />
                      {isRefreshing
                        ? t("refreshFromIdPLoading")
                        : t("refreshFromIdPButton", {
                            provider: refreshProvider,
                          })}
                    </Button>
                  </div>
                );
              })()}

              <div className="space-y-2">
                <Label htmlFor="timezone">{t("timezone")}</Label>
                {isEditMode ? (
                  <Select value={timezone} onValueChange={setTimezone}>
                    <SelectTrigger id="timezone">
                      <SelectValue placeholder={t("selectTimezone")} />
                    </SelectTrigger>
                    <SelectContent>
                      {timezoneOptions(user?.timezone, timezone).map((tz) => (
                        <SelectItem key={tz.value} value={tz.value}>
                          {tz.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <Input
                    id="timezone"
                    readOnly
                    className={READ_ONLY_FIELD}
                    value={
                      timezoneOptions(user?.timezone, timezone).find(
                        (tz) => tz.value === timezone,
                      )?.label ?? timezone
                    }
                  />
                )}
                <p className="text-xs text-slate-500">{t("timezoneDesc")}</p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="locale">{t("locale")}</Label>
                {isEditMode ? (
                  <Select value={locale} onValueChange={setLocale}>
                    <SelectTrigger id="locale">
                      <SelectValue placeholder={t("selectLocale")} />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="ja">{t("localeJa")}</SelectItem>
                      <SelectItem value="en">{t("localeEn")}</SelectItem>
                    </SelectContent>
                  </Select>
                ) : (
                  <Input
                    id="locale"
                    readOnly
                    className={READ_ONLY_FIELD}
                    value={locale === "ja" ? t("localeJa") : t("localeEn")}
                  />
                )}
                <p className="text-xs text-slate-500">{t("localeDesc")}</p>
              </div>

              {isSystemAdmin(user, systemFeatures) && (
                <div className="space-y-2">
                  <Label htmlFor="role">{t("systemRole")}</Label>
                  <Input
                    id="role"
                    value={t("systemAdmin")}
                    readOnly
                    className={`${READ_ONLY_FIELD} font-medium text-red-700 dark:text-red-400`}
                  />
                  <p className="text-xs text-muted-foreground">
                    {t("elevatedPrivileges")}
                  </p>
                </div>
              )}

              {isEditMode && (
                <div className="flex gap-2 pt-2">
                  <Button onClick={handleSaveProfile}>
                    <Save className="h-4 w-4 mr-2" />
                    {tCommon("saveChanges")}
                  </Button>
                  <Button
                    variant="outline"
                    onClick={() => {
                      setIsEditMode(false);
                      setName(user.name || "");
                      setTimezone(user.timezone || "UTC");
                      setLocale(user.locale || "en");
                    }}
                  >
                    {tCommon("cancel")}
                  </Button>
                </div>
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* Connected accounts (Issue #517): link/unlink Google & GitHub.
          The read-only "Sign-in method" field above (#514) and the
          refresh-from-IdP control (#515) are intentionally retained — they are
          covered by an extensive test suite and serve a distinct purpose
          (current method display + IdP profile refresh) from this management
          section, so removing them was judged riskier than additive mounting. */}
      <section id="profile-sign-in" tabIndex={-1} aria-label={t("sections.signIn")} className="scroll-mt-24">
      <ConnectedAccounts
        hasPasskey={hasPasskey}
        onProvidersChanged={() => {
          setProvidersVersion((v) => v + 1);
          // Unlinking repoints `auth_provider` server-side (#1751).
          void refetchUser();
        }}
      />

      </section>

      {/* Linked accounts (Issue #1784): two accounts of one person. */}
      <section id="profile-linked-accounts" tabIndex={-1} aria-label={t("sections.linkedAccounts")} className="scroll-mt-24"><LinkedAccounts /></section>

      {/* Password (Issue #1678): set up / change / remove. */}
      <PasskeySettings key={`passkeys-${user?.id}`} passwordSetup={passwordSetup} linkedProviders={linkedProviders} onAvailabilityChange={setHasPasskey} />
      <section id="profile-password" tabIndex={-1} aria-label={t("sections.password")} className="scroll-mt-24"><PasswordSettings passwordSetup={passwordSetup} hasPasskey={hasPasskey} providersVersion={providersVersion} /></section>

      <MfaSettings key={`mfa-${user?.id}`} />

      {/* Recent sign-ins (Issue #3164): the account's own, last 30 days. */}
      <section id="profile-sign-ins" tabIndex={-1} aria-label={t("sections.recentSignIns")} className="scroll-mt-24"><RecentSignIns key={`sign-ins-${user?.id}`} /></section>

      {/* Theme & Appearance */}
      <Card id="profile-appearance" tabIndex={-1} aria-label={t("sections.appearance")} className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            {isDarkMode ? (
              <Moon className="h-5 w-5" />
            ) : (
              <Sun className="h-5 w-5" />
            )}
            {t("themeAppearance")}
          </CardTitle>
          <CardDescription>{t("themeAppearanceDesc")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center justify-between">
            <div className="space-y-0.5">
              <Label htmlFor="dark-mode">{t("darkMode")}</Label>
              <p className="text-sm text-slate-500">{t("darkModeDesc")}</p>
            </div>
            <Switch
              id="dark-mode"
              checked={isDarkMode}
              onCheckedChange={handleToggleDarkMode}
            />
          </div>
        </CardContent>
      </Card>

      {/* Announcement emails (Issue #2761): opt in / out, history kept server-side.
          Mounted always (the card asks the server whether it shows), but
          hidden until it does: no empty landmark or skeleton on deployments
          that do not offer the emails. */}
      <section id="profile-emails" tabIndex={-1} aria-label={t("sections.emails")} hidden={!showEmails} className="scroll-mt-24"><AnnouncementEmailSettings key={`emails-${user?.id}`} onVisibilityChange={setShowEmails} /></section>

      {/* Service notices in AI tools (Issue #2762): the person's own opt-in,
          off by default. Mounted and hidden like the Emails card above. */}
      <section id="profile-mcp-notices" tabIndex={-1} aria-label={t("sections.mcpNotices")} hidden={!showMcpNotices} className="scroll-mt-24"><McpNoticeSettings key={`mcp-notices-${user?.id}`} onVisibilityChange={setShowMcpNotices} /></section>

      {/* Workspace management (Issue #2919): only where the deployment serves it. */}
      {showWorkspaces && (
        <section id="profile-workspaces" tabIndex={-1} aria-label={t("sections.workspaces")} className="scroll-mt-24"><WorkspaceManagementLink /></section>
      )}

      {/* Referral code (Issue #3310): asks the server only while the program is
          on, and is hidden once the user can no longer redeem. */}
      {referralsEnabled && (
        <section id="profile-referral" tabIndex={-1} aria-label={t("sections.referral")} hidden={!showReferral} className="scroll-mt-24"><ReferralCodeSettings key={`referral-${user?.id}`} onVisibilityChange={setShowReferral} /></section>
      )}

      {/* Danger zone: self-serve account & data deletion (Issue #953) */}
      <section id="profile-deletion" tabIndex={-1} aria-label={t("sections.deletion")} className="scroll-mt-24"><DeleteAccountSection /></section>
    </PageContainer>
  );
}
