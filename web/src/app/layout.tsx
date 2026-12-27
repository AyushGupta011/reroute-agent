import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Travel Disruption Recovery Agent — Mock Demo",
  description:
    "Interactive mock demo for flight cancellation recovery, approval gates, and audit timelines.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <body className="min-h-screen antialiased">{children}</body>
    </html>
  );
}
