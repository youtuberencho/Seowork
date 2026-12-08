# The Nextwork SEO Autopilot (free stack)

Roz thenextwork.in par ek SEO blog post apne aap schedule aur publish karta hai. Sab free tools par chalta hai.

| Kaam | Tool | Kharcha |
|---|---|---|
| Blog likhna, keywords chunna | Google Gemini API (free tier) | Free |
| Images | Cloudflare Workers AI, FLUX model (free 10,000 neurons/din, ek image lagbhag 60) | Free |
| Research | DuckDuckGo results + Google autocomplete | Free |
| Roz chalana | GitHub Actions (private repo me 2,000 min/mahina free, hamein ~300 chahiye) | Free |
| Posting | WordPress REST API + Yoast | Free |

## Ye kya karta hai
- Roz 6 AM IST (aur 6 PM IST backup) chalta hai.
- WordPress me hamesha agle 7 din ke posts schedule rakhta hai (har din 9 AM IST). Kisi din API fail ho to buffer se post jaata rahega, aur GitHub aapko email karega.
- Har post: agla keyword, live search research, 1300-2000 words, quality check, 2-3 AI images (WebP + alt text), category/tags, internal links, FAQ schema, Yoast focus keyphrase / SEO title / meta description.
- Jab 10 se kam keywords bachte hain, Google autocomplete se naye long-tail keywords khud dhoondh kar jod deta hai.

## Free tier ki limits (imandari se)
- Gemini free: Flash model par lagbhag 20 requests/din. Hamein roz 2-5 chahiye, to kaafi hai. Limit bhar jaye to code Flash-Lite par chala jata hai.
- Free tier me Google aapke prompts aur jawab apne models sudharne ke liye use kar sakta hai. Blog to waise bhi public hota hai, isliye problem nahi, par usme koi private info nahi daalte.
- Google kabhi bhi free limits badal sakta hai. Aisa hua to GitHub email karega aur 7 din ka buffer time dega.
- Gemini Flash ki writing achhi hai, par paid top models jitni nahi. Quality check fail ho to post dobara likhwaya jata hai.

## Setup (ek baar)
1. **WordPress:** Editor user + Application Password (ho gaya). WPCode plugin me `wordpress/yoast-rest-fields.php` ka snippet "Run everywhere" par activate.
2. **Gemini key:** aistudio.google.com → Get API key → Create API key (billing mat jodna, tab free rahega).
3. **Cloudflare:** dash.cloudflare.com par free account → Workers AI → "Use REST API" → Account ID copy karo aur "Create a Workers AI API Token" se token banao.
4. **GitHub repo → Settings → Secrets and variables → Actions → New repository secret:**
   `GEMINI_API_KEY`, `CF_ACCOUNT_ID`, `CF_API_TOKEN`, `WP_USER` (WordPress username), `WP_APP_PASSWORD`
5. Actions tab → "Daily SEO blog" → Run workflow.

## Roz kuch karne ki zaroorat nahi
Kabhi-kabhi WordPress → Posts → Scheduled dekh lo. Koi post pasand na aaye to edit ya delete kar do, system khaali din apne aap bhar dega.
