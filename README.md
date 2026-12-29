# Přehled statistik ze Steamu
Dashboard fungující přes Steamlit, který bere data z Steam Web API. 
Načte profil, odznaky, přátele, celkovou a nedávnou dobu hraní, jednotlivé hry a jejich achievementy.

Ke spuštění jsou potřeba balíčky z requirements.txt

Do terminálu zadat tento příkaz:
& "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe" -m streamlit run Dashboard.py

Pak zadat Steam Web API klíč a SteamID64 a dát načíst hry.

(Na načtení je potřeba mít povolené zobrazení podrobností o hrách na profilu na Steamu, jinak se nic neukáže)
