/**
 * ActionButton Component
 *
 * A Button with `loading` and `icon` props. It renders the shared Button
 * (#3137), so every primary action reads the `--primary` token.
 * Issue #31: Frontend Redesign Phase 5
 */

import { ReactNode } from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { InlineSpinner } from "@/components/common/LoadingState";
import { cn } from "@/lib/utils/cn";

type ButtonVariant =
  | "primary"
  | "secondary"
  | "outline"
  | "ghost"
  | "danger"
  | "success";
type ButtonSize = "sm" | "md" | "lg";

interface ActionButtonProps extends Omit<ButtonProps, "variant" | "size"> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  children: ReactNode;
  icon?: ReactNode;
  loading?: boolean;
  fullWidth?: boolean;
}

const variantMap: Record<ButtonVariant, ButtonProps["variant"]> = {
  primary: "default",
  success: "default",
  secondary: "secondary",
  outline: "outline",
  ghost: "ghost",
  danger: "destructive",
};

const sizeMap: Record<ButtonSize, ButtonProps["size"]> = {
  sm: "sm",
  md: "default",
  lg: "lg",
};

export function ActionButton({
  variant = "primary",
  size = "md",
  children,
  icon,
  loading = false,
  fullWidth = false,
  className,
  disabled,
  ...props
}: ActionButtonProps) {
  return (
    <Button
      variant={variantMap[variant]}
      size={sizeMap[size]}
      className={cn(fullWidth && "w-full", className)}
      disabled={disabled || loading}
      {...props}
    >
      {loading && <InlineSpinner size="sm" />}
      {icon && !loading && icon}
      {children}
    </Button>
  );
}
