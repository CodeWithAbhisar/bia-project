"use client";
import { useEffect } from "react";
import { RefreshCw, RotateCcw } from "lucide-react";

export default function Error({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error("Dashboard caught client error:", error);
  }, [error]);

  const handleResetSession = () => {
    try {
      localStorage.removeItem("token");
      localStorage.removeItem("user_profile");
    } catch {}
    window.location.reload();
  };

  return (
    <div className="min-h-screen bg-[#FAF7F2] flex items-center justify-center p-6 text-stone-900 text-center">
      <div className="bg-white border border-[#EBE5DB] p-8 sm:p-10 rounded-3xl max-w-md w-full shadow-[0_20px_50px_rgba(10,22,40,0.08)]">
        <div className="w-14 h-14 rounded-2xl bg-[#FAF7F2] border border-[#DDD5C9] text-[#8A6A34] flex items-center justify-center mx-auto mb-4">
          <RefreshCw size={28} className="animate-spin-slow" />
        </div>
        <h2 className="text-xl font-serif font-extrabold text-[#111827] mb-2">Workspace Refresh Needed</h2>
        <p className="text-xs text-[#7A746B] mb-6 leading-relaxed">
          {error?.message || "A cache update was completed on your workspace. Click reload to refresh smoothly."}
        </p>
        <div className="flex flex-col gap-3">
          <button
            onClick={() => reset()}
            className="w-full py-3 bg-[#0A1628] hover:bg-[#15253F] text-[#F5EAD4] rounded-xl text-xs font-bold transition-all shadow-md cursor-pointer"
          >
            Reload Page
          </button>
          <button
            onClick={handleResetSession}
            className="w-full py-3 bg-[#FAF7F2] hover:bg-[#F5EFE6] border border-[#DDD5C9] text-[#2C2417] rounded-xl text-xs font-semibold transition-all flex items-center justify-center gap-2 cursor-pointer"
          >
            <RotateCcw size={14} /> Clear Cache & Log In
          </button>
        </div>
      </div>
    </div>
  );
}
