import "./globals.css";
export const metadata = { title: "AI Business OS", description: "AI-assisted company operations" };
export default function RootLayout({ children }: Readonly<{children: React.ReactNode}>) {
  return <html lang="ar" dir="rtl"><body>{children}</body></html>;
}
