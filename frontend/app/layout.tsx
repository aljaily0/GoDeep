import "./globals.css";
import { themeInitScript } from "./_design-system/theme/theme";
export const metadata = { title: "AI Business OS", description: "AI-assisted company operations" };
export default function RootLayout({ children }: Readonly<{children: React.ReactNode}>) {
  return (
    <html lang="ar" dir="rtl" suppressHydrationWarning>
      <head><script dangerouslySetInnerHTML={{ __html: themeInitScript }} /></head>
      <body>{children}</body>
    </html>
  );
}
