// Property Data from Django - these will be set by the template
// const properties = {{ properties_json|safe }};
// const filterRanges = {{ filter_ranges_json|safe }};
// const isFavoritesPage = {{ is_favorites_page|default:False|yesno:"true,false" }};

console.log('Properties loaded:', properties.length);
console.log('Filter ranges:', filterRanges);

// Sub-neighborhood keyword groups — order matters, first match wins.
// These aren't in Airtable's Location field, so we derive them from the
// free-text address instead (verified these terms show up reliably there).
const NEIGHBORHOOD_KEYWORDS = [
    // Ikoyi
    { label: 'Old Ikoyi', keywords: ['old ikoyi'] },
    { label: 'Banana Island', keywords: ['banana island'] },
    { label: 'Parkview', keywords: ['parkview', 'park view'] },
    { label: 'Osborne 1&2', keywords: ['osborne'] },
    { label: 'SW Ikoyi', keywords: ['sw ikoyi', 'south west ikoyi'] },
    // Victoria Island
    { label: 'Eko Atlantic', keywords: ['eko atlantic'] },
    { label: 'Oniru', keywords: ['oniru'] },
    { label: 'Adeola Odeku', keywords: ['adeola odeku'] },
    { label: 'Ademola Adetokunbo', keywords: ['ademola adetokunbo', 'adetokunbo ademola'] },
    // Lekki
    { label: 'Lekki Foreshore', keywords: ['lekki foreshore', 'foreshore'] },
    { label: 'U3 Estate', keywords: ['u3 estate', 'u3'] },
    { label: 'Orange Island', keywords: ['orange island'] },
    { label: 'Cowrie Creek', keywords: ['cowrie creek', 'cowrie'] },
    { label: 'Pinnock Beach Estate', keywords: ['pinnock beach', 'pinnock'] },
    { label: 'Osapa', keywords: ['osapa'] },
    { label: 'Chevron', keywords: ['chevron'] },
];

const extractNeighborhood = (address) => {
    if (!address) return null;
    const addressLower = address.toLowerCase();
    for (const { label, keywords } of NEIGHBORHOOD_KEYWORDS) {
        if (keywords.some(kw => addressLower.includes(kw))) return label;
    }
    return null;
};

// Amenity-name keywords that indicate a waterfront property. Amenity data is
// free text from Airtable ("Waterfront", "Water front", "Panoramic water
// view", etc.) rather than a clean boolean, so we match on substrings.
const WATERFRONT_KEYWORDS = ['waterfront', 'water front', 'waterview', 'water view', 'panoramic water'];

// Delivered: the completion date has passed, or the newest progress update says so.
// Mirrors the "completed" rule in properties.views._curated_sections.
const isCompletedProperty = (property) => {
    if (property.completion_date && new Date(property.completion_date) <= new Date()) return true;
    const latest = (property.progress || [])[0];
    return !!latest && latest.stage === 'Completed';
};

const isWaterfrontProperty = (property) => {
    const amenities = property.amenities || [];
    return amenities.some(a => {
        const name = (a.name || '').toLowerCase();
        return WATERFRONT_KEYWORDS.some(kw => name.includes(kw));
    });
};

properties.forEach(property => {
    property.neighborhood = extractNeighborhood(property.address);
    property.isWaterfront = isWaterfrontProperty(property);
});

const favoritePropertyIds = new Set(
    properties.filter(prop => prop.is_favorite).map(prop => prop.id)
);

// In-page views (property modal, "View all") push a history entry tagged with
// one of these, so Back/Forward step through them like real pages.
const cwHistoryState = () => (history.state && history.state.cw) || null;

window.addEventListener('popstate', () => {
    const state = cwHistoryState();
    if (state !== 'modal' && selectedProperty) hidePropertyModal();
    if (state === null && locationViewState.active) hideLocationViewAll();
});

const getCookie = (name) => {
    if (!document.cookie) return null;
    const cookie = document.cookie.split('; ').find(row => row.startsWith(`${name}=`));
    return cookie ? decodeURIComponent(cookie.split('=')[1]) : null;
};

const getCsrfToken = () => getCookie('csrftoken');

const favoriteEndpoint = (propertyId) => `/api/properties/${propertyId}/favorite/`;

const getHeartIcon = (isActive) => isActive
    ? `<svg class="w-4 h-4" viewBox="0 0 24 24" fill="currentColor" stroke="none"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5A4.5 4.5 0 016.5 4 5.38 5.38 0 0112 6.09 5.38 5.38 0 0117.5 4 4.5 4.5 0 0122 8.5c0 3.78-3.4 6.86-8.55 11.54z"/></svg>`
    : `<svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5A4.5 4.5 0 016.5 4 5.38 5.38 0 0112 6.09 5.38 5.38 0 0117.5 4 4.5 4.5 0 0122 8.5c0 3.78-3.4 6.86-8.55 11.54z"/></svg>`;

const favoriteButtonTemplate = (property) => `
    <button
        type="button"
        class="favorite-toggle heart-btn-v2 ${property.is_favorite ? 'saved' : ''}"
        data-property-id="${property.id}"
        aria-pressed="${property.is_favorite}"
        aria-label="${property.is_favorite ? 'Remove from favourites' : 'Save to favourites'}"
    >
        ${getHeartIcon(property.is_favorite)}
    </button>
`;

const updateFavoriteButtonVisual = (button, isFavorite) => {
    if (!button) return;
    button.setAttribute('aria-pressed', isFavorite);
    button.setAttribute('aria-label', isFavorite ? 'Remove from favourites' : 'Save to favourites');
    button.innerHTML = getHeartIcon(isFavorite);
    button.classList.toggle('saved', isFavorite);
};

const applyFavoriteState = (propertyId, isFavorite) => {
    if (isFavorite) {
        favoritePropertyIds.add(propertyId);
    } else {
        favoritePropertyIds.delete(propertyId);
    }
    const property = properties.find(prop => prop.id === propertyId);
    if (property) {
        property.is_favorite = isFavorite;
    }
};

// Currency conversion rate (fetched dynamically with fallback)
let nairaToUsdRate = 0.0012; // Fallback rate if API fails
let lastExchangeRateUpdate = null;
let currentCurrency = 'NGN'; // Default to Naira

const EXCHANGE_RATE_ENDPOINT = 'https://api.exchangerate-api.com/v4/latest/USD';

const fetchExchangeRate = async () => {
    try {
        const response = await fetch(EXCHANGE_RATE_ENDPOINT);
        if (!response.ok) {
            throw new Error(`Exchange rate request failed with status ${response.status}`);
        }
        const data = await response.json();
        const usdToNgnRate = data?.rates?.NGN;
        if (usdToNgnRate) {
            nairaToUsdRate = 1 / usdToNgnRate;
            lastExchangeRateUpdate = new Date();
            console.log(`Exchange rate updated. 1 NGN = ${nairaToUsdRate.toFixed(6)} USD (updated ${lastExchangeRateUpdate.toISOString()})`);
        } else {
            console.warn('NGN rate missing from exchange rate API response. Retaining previous rate.');
        }
    } catch (error) {
        console.error('Failed to fetch exchange rate. Using fallback rate:', nairaToUsdRate, error);
    }
};

// Fetch the latest exchange rate on load
fetchExchangeRate();

// Filter state
const filters = {
    search: '',
    location: 'all',
    neighborhood: 'all',
    waterfrontOnly: false,
    bedrooms: 'all',
    completionQuarter: 'all',
    completionYear: 'all',
    luxury: 'all',
    priceRange: [filterRanges.min_price, filterRanges.max_price],
    sqftRange: [filterRanges.min_sqft || 0, filterRanges.max_sqft || 10000],
    sortBy: 'featured'
};

let selectedProperty = null;
let carouselIndex = 0;
let filtersVisible = true;
let selectedForComparison = new Set(); // Track properties selected for comparison
let locationViewState = { active: false, location: null, propertyIds: [] };

const formatCurrency = (value) => {
    if (!value || value === 0) {
        return "Price on Request";
    }
    if (currentCurrency === 'USD') {
        const usdValue = value * nairaToUsdRate;
        return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(usdValue);
    } else {
        return new Intl.NumberFormat("en-NG", { style: "currency", currency: "NGN", maximumFractionDigits: 0 }).format(value);
    }
};
const formatNumber = (value) => value.toLocaleString("en-US");

const toggleCurrency = async () => {
    if (currentCurrency === 'NGN') {
        await fetchExchangeRate();
    }
    currentCurrency = currentCurrency === 'NGN' ? 'USD' : 'NGN';
    const currencyLabel = document.getElementById('currencyLabel');
    if (currencyLabel) currencyLabel.textContent = currentCurrency === 'NGN' ? 'Switch to USD' : 'Switch to NGN';
    const navCurrencyLabel = document.getElementById('navCurrencyLabel');
    if (navCurrencyLabel) navCurrencyLabel.textContent = currentCurrency === 'NGN' ? '₦ NGN' : '$ USD';
    renderCards();
    // Update price range label
    updatePriceLabel();
    // Update location view grid if user is viewing a single location
    renderActiveLocationView();
    // Update modal if open
    if (selectedProperty) {
        const minConfig = selectedProperty.configurations.reduce((min, c) => c.price < min.price ? c : min);
        document.getElementById("modalPrice").textContent = formatCurrency(minConfig.price);
        // Update configurations in modal
        document.getElementById("modalConfigurations").innerHTML = selectedProperty.configurations.map(config => `
            <div class="rounded-xl sm:rounded-2xl border border-slate-200 bg-gradient-to-br from-slate-50 to-white p-3 sm:p-4 shadow-sm">
                <div class="flex justify-between items-start gap-2">
                    <div class="flex-1 min-w-0">
                        <p class="font-semibold text-slate-900 text-sm sm:text-base truncate">${config.type}</p>
                        <p class="text-xs sm:text-sm text-slate-600 mt-1">${config.bedrooms} bed " ${config.bathrooms} bath " ${formatNumber(config.square_footage)} sqm</p>
                    </div>
                    <div class="text-right flex-shrink-0">
                        <p class="text-base sm:text-lg font-semibold text-rose-500">${formatCurrency(config.price)}</p>
                <span class="status-v2 ${config.is_available ? 'available' : 'sold'}" style="padding:3px 8px;margin-top:4px;"><span class="dot"></span>${config.is_available ? 'Available' : 'Sold out'}</span>
                    </div>
                </div>
            </div>
        `).join('');
    }
};

const statusStyles = {
    completed: "bg-emerald-100 border border-emerald-200 text-emerald-700",
    in_progress: "bg-amber-100 border border-amber-200 text-amber-700"
};

const badgePalette = {
    luxurious: "from-rose-500/90 via-rose-400/80 to-fuchsia-500/70",
    non_luxurious: "from-sky-500/80 via-sky-400/70 to-cyan-400/70"
};

// The Where / Type / Beds pills in the search bar summarise what the panel
// below is currently filtering on (they used to read "Any" permanently).
const updateSegPills = () => {
    const set = (key, text) => {
        const el = document.querySelector(`.seg-value[data-seg="${key}"]`);
        if (el) el.textContent = text;
    };
    const where = filters.neighborhood !== 'all' ? filters.neighborhood
        : (filters.location !== 'all' ? filters.location : 'Any');
    set('where', where);
    set('type', filters.luxury === 'all' ? 'Any' : (filters.luxury === 'luxurious' ? 'Luxury' : 'Standard'));
    const beds = filters.bedrooms;
    set('beds', beds === 'all' ? 'Any' : (beds === '0' ? 'Studio' : beds));
};

const updateActiveFilterCount = () => {
    let count = 0;
    if (filters.search) count++;
    if (filters.location !== 'all') count++;
    if (filters.neighborhood !== 'all') count++;
    if (filters.waterfrontOnly) count++;
    if (filters.bedrooms !== 'all') count++;
    if (filters.completionQuarter !== 'all') count++;
    if (filters.completionYear !== 'all') count++;
    if (filters.luxury !== 'all') count++;
    // Only count price filter if it's different from the initial range
    if (filters.priceRange[0] !== filterRanges.min_price || filters.priceRange[1] !== filterRanges.max_price) count++;
    // Only count sqft filter if it's different from the initial range
    if (filters.sqftRange[0] !== (filterRanges.min_sqft || 0) || filters.sqftRange[1] !== (filterRanges.max_sqft || 10000)) count++;

    updateSegPills();

    const badge = document.getElementById('activeFilterCount');
    if (count > 0) {
        badge.textContent = count;
        badge.classList.remove('hidden');
        badge.classList.add('flex');
    } else {
        badge.classList.add('hidden');
        badge.classList.remove('flex');
    }
};

const toggleFilterBar = () => {
    filtersVisible = !filtersVisible;
    const content = document.getElementById('filterContent');
    const icon = document.getElementById('toggleFiltersIcon'); // optional in v3
    if (!content) return;

    if (filtersVisible) {
        content.style.maxHeight = content.scrollHeight + 'px';
        content.style.opacity = '1';
        content.style.pointerEvents = 'auto';
        if (icon) icon.style.transform = 'rotate(0deg)';
    } else {
        content.style.maxHeight = '0';
        content.style.opacity = '0';
        // opacity alone doesn't stop clicks, and the panel's own padding keeps
        // it a few pixels tall even at max-height:0, leaving an invisible but
        // clickable strip under the search bar with the real <select>s in it.
        content.style.pointerEvents = 'none';
        if (icon) icon.style.transform = 'rotate(180deg)';
    }
};

const updateStats = (properties) => {
    // Update stats if elements exist (optional feature)
    const statTotal = document.getElementById("statTotal");
    if (statTotal) statTotal.textContent = properties.length;

    const statValue = document.getElementById("statValue");
    if (statValue) {
        const totalValue = properties.reduce((sum, p) => sum + Math.min(...p.configurations.map(c => c.price)), 0);
        statValue.textContent = formatCurrency(totalValue);
    }

    const statLuxury = document.getElementById("statLuxury");
    if (statLuxury) {
        const luxuryCount = properties.filter(p => p.luxury_status === 'luxurious').length;
        statLuxury.textContent = luxuryCount;
    }

    const statCompleted = document.getElementById("statCompleted");
    if (statCompleted) {
        const completedCount = properties.filter(isCompletedProperty).length;
        statCompleted.textContent = completedCount;
    }
};

// Splits the search box into plain words plus an optional bedroom count, so
// "eko atlantic 2 bed" means "Eko Atlantic" AND a 2-bedroom unit rather than
// a literal phrase that matches nothing.
const parseSearch = (raw) => {
    let beds = null;
    const text = (raw || '').toLowerCase().replace(
        /(\d+)\s*\+?\s*-?\s*(?:bed(?:room)?s?|br)\b/g,
        (_, n) => { beds = parseInt(n, 10); return ' '; }
    );
    return { tokens: text.split(/[\s,]+/).filter(Boolean), beds };
};

const bedroomsMatch = (config, wanted) => {
    if (wanted === null || wanted === 'all') return true;
    if (wanted === '5+') return config.bedrooms >= 5;
    const n = parseInt(wanted, 10);
    return n >= 5 ? config.bedrooms >= 5 : config.bedrooms === n;
};

const getFilteredProperties = () => {
    const search = parseSearch(filters.search);

    let filtered = properties.filter((property) => {
        const haystack = `${property.name} ${property.address} ${property.location || ''} ${property.neighborhood || ''}`.toLowerCase();
        const matchesSearch = search.tokens.every(token => haystack.includes(token));

        const matchesLocation = filters.location === 'all' || property.location === filters.location;

        const matchesNeighborhood = filters.neighborhood === 'all' || property.neighborhood === filters.neighborhood;

        const matchesWaterfront = !filters.waterfrontOnly || property.isWaterfront;

        const matchesCompletion = () => {
            if (!property.completion_date) return true;

            const completionDate = new Date(property.completion_date);
            const month = completionDate.getMonth() + 1; // JavaScript months are 0-indexed
            const year = completionDate.getFullYear();
            const propQuarter = Math.floor((month - 1) / 3) + 1;

            const matchesQuarter = filters.completionQuarter === 'all' ||
                                  parseInt(filters.completionQuarter) === propQuarter;
            const matchesYear = filters.completionYear === 'all' ||
                               parseInt(filters.completionYear) === year;

            return matchesQuarter && matchesYear;
        };

        const matchesLuxury = filters.luxury === 'all' || property.luxury_status === filters.luxury;

        // Bedrooms, price and size must all hold for the SAME unit. Testing
        // each against "any unit" let a development through when, say, its
        // 2-bed was out of budget but its 4-bed was in range.
        // (price === 0 means "Price on Request" and always passes the price test.)
        const matchesUnit = property.configurations.some(c =>
            bedroomsMatch(c, filters.bedrooms) &&
            bedroomsMatch(c, search.beds) &&
            (c.price === 0 || (c.price >= filters.priceRange[0] && c.price <= filters.priceRange[1])) &&
            c.square_footage >= filters.sqftRange[0] && c.square_footage <= filters.sqftRange[1]
        );

        return matchesSearch && matchesLocation && matchesNeighborhood && matchesWaterfront &&
            matchesCompletion() && matchesLuxury && matchesUnit;
    });

    // Apply sorting
    switch (filters.sortBy) {
        case 'price-asc':
            filtered.sort((a, b) => {
                const minA = Math.min(...a.configurations.map(c => c.price || Number.MAX_SAFE_INTEGER));
                const minB = Math.min(...b.configurations.map(c => c.price || Number.MAX_SAFE_INTEGER));
                return minA - minB;
            });
            break;
        case 'price-desc':
            filtered.sort((a, b) => {
                const minA = Math.min(...a.configurations.map(c => c.price || Number.MAX_SAFE_INTEGER));
                const minB = Math.min(...b.configurations.map(c => c.price || Number.MAX_SAFE_INTEGER));
                return minB - minA;
            });
            break;
        case 'newest':
            filtered.sort((a, b) => new Date(b.completion_date) - new Date(a.completion_date));
            break;
    }

    return filtered;
};

// ——— v3 helpers: agent-led card pieces ———
const getInitials = (name) => {
    if (!name) return 'CW';
    const parts = name.trim().split(/\s+/);
    return (parts[0][0] + (parts[1] ? parts[1][0] : '')).toUpperCase();
};

// Prefilled WhatsApp enquiry message for a property.
const waMessage = (property) => {
    const loc = (property.address || '').split(',')[0] || property.location || '';
    const configs = property.configurations || [];
    const minConfig = configs.length ? configs.reduce((min, c) => c.price < min.price ? c : min) : null;
    const price = (minConfig && minConfig.price) ? formatCurrency(minConfig.price) : 'Price on Request';
    return CWCards.enquiryMessage({
        contactName: property.contact_name,
        propertyName: property.name,
        location: loc,
        priceStr: price,
        url: `${window.location.origin}/property/${property.id}/`,
    });
};

// wa.me link with the prefilled enquiry text.
const waLink = (property) => {
    const num = formatWhatsAppNumber(extractPhoneNumber(property.contact_phone || ''));
    return `https://wa.me/${num}?text=${encodeURIComponent(waMessage(property))}`;
};

const propertyType = (property) => {
    const t = property.configurations && property.configurations[0] && property.configurations[0].type;
    return t || 'Residence';
};

// Listing badge: the model has no listing_type field yet, so this defaults to
// "For Sale" (placeholder). Wire to real data once a listing_type field exists.
const LISTING_DEFAULT = 'For Sale';

// Sold-out listings swap the "For Sale" badge; Top Pick / Fast-selling add one.
const badgePills = (property) => `
    ${property.is_sold_out
        ? '<span class="badge navy"><span class="dot"></span>Sold Out</span>'
        : `<span class="badge gold"><span class="dot"></span>${LISTING_DEFAULT}</span>`}
    ${property.is_top_pick ? '<span class="badge gold"><span class="dot"></span>CW Top Pick</span>' : ''}
    ${property.is_fast_selling ? '<span class="badge green"><span class="dot"></span>Selling Fast</span>' : ''}
    <span class="badge type"><span class="dot"></span>${propertyType(property)}</span>`;

const WA_ICON = '<svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor"><path d="M12.04 2C6.58 2 2.13 6.45 2.13 11.91c0 1.75.46 3.45 1.32 4.95L2 22l5.25-1.38a9.9 9.9 0 0 0 4.79 1.22h.01c5.46 0 9.91-4.45 9.91-9.91 0-2.65-1.03-5.14-2.9-7.01A9.82 9.82 0 0 0 12.04 2zm0 1.8c2.17 0 4.21.85 5.75 2.38a8.06 8.06 0 0 1 2.38 5.73c0 4.48-3.65 8.12-8.13 8.12a8.1 8.1 0 0 1-4.13-1.13l-.3-.18-3.07.8.82-3-.19-.31a8.06 8.06 0 0 1-1.24-4.3c0-4.48 3.65-8.12 8.12-8.12zm4.7 10.18c-.26-.13-1.52-.75-1.75-.83-.24-.09-.41-.13-.58.13-.17.26-.67.83-.82 1-.15.17-.3.19-.56.06-.26-.13-1.08-.4-2.06-1.27-.76-.68-1.28-1.52-1.43-1.78-.15-.26-.02-.4.11-.53.12-.12.26-.3.39-.46.13-.15.17-.26.26-.43.09-.17.04-.32-.02-.45-.06-.13-.58-1.4-.8-1.92-.21-.5-.42-.43-.58-.44l-.5-.01c-.17 0-.45.06-.68.32-.24.26-.9.88-.9 2.15s.92 2.5 1.05 2.66c.13.17 1.8 2.76 4.38 3.87.61.26 1.09.42 1.46.54.61.2 1.17.17 1.61.1.49-.07 1.52-.62 1.73-1.22.21-.6.21-1.11.15-1.22-.06-.11-.24-.17-.5-.3z"/></svg>';

const agentRowTemplate = (property) => {
    if (!property.contact_name && !property.contact_phone) return '';
    const name = property.contact_name || 'CW Offplan Real Estate';
    const phone = property.contact_phone || '';
    const actions = phone ? `
        <a href="${waLink(property)}" target="_blank" rel="noopener" class="act wa agent-action" title="WhatsApp ${name}" onclick="event.stopPropagation();">${WA_ICON}</a>` : '';
    return `
        <div class="card-divider"></div>
        <div class="agent-row">
            ${property.agent_photo
                ? `<img class="agent-avatar agent-photo" src="${property.agent_photo}" alt="${name}" loading="lazy" />`
                : `<div class="agent-avatar">${getInitials(property.contact_name)}</div>`}
            <span class="agent-name">${name}</span>
            <div style="flex:1;"></div>
            ${actions}
        </div>`;
};

// v3 card. variant 'overlay' = CardA (image fills, text over navy gradient, specs row);
// 'split' = CardB (image top, white panel: area title, price, name, agent row).
// rail = horizontal-scroll sizing (fixed 280×360); grid view-all passes rail:false.
const createPropertyCard = (property, opts = {}) => {
    // skipTag: the flag a curated row is built from, so its cards don't repeat the row's title.
    const { variant = 'split', rail = true, width = 236, skipTag = null } = opts;

    const minConfig = property.configurations.reduce((min, c) => c.price < min.price ? c : min);
    const maxBedrooms = Math.max(...property.configurations.map(c => c.bedrooms));
    const minBedrooms = Math.min(...property.configurations.map(c => c.bedrooms));
    const maxBathrooms = Math.max(...property.configurations.map(c => c.bathrooms));
    const avgSqft = Math.round(property.configurations.reduce((sum, c) => sum + c.square_footage, 0) / property.configurations.length);
    const bedsLabel = minBedrooms === 0 ? 'Studio' : minBedrooms === maxBedrooms ? `${minBedrooms}` : `${minBedrooms}-${maxBedrooms}`;
    const neighborhood = (property.address || '').split(',')[0];

    const card = document.createElement("article");
    const isSelected = selectedForComparison.has(property.id);

    const compareCheckbox = `
        <div class="compare-checkbox" role="button" tabindex="0" aria-pressed="${isSelected}" aria-label="${isSelected ? 'Remove from comparison' : 'Add to comparison'}" title="${isSelected ? 'In comparison. Click to remove' : 'Compare'}" style="width:32px;height:32px;border-radius:50%;background:${isSelected ? 'var(--navy)' : 'rgba(255,255,255,0.92)'};display:flex;align-items:center;justify-content:center;cursor:pointer;box-shadow:${isSelected ? '0 0 0 3px rgba(28,35,80,0.30), 0 2px 8px rgba(20,24,46,0.12)' : '0 2px 8px rgba(20,24,46,0.12)'};" data-property-id="${property.id}">
            ${isSelected ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="3"><path d="M5 13l4 4L19 7"/></svg>' : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#1C2350" stroke-width="2"><path d="M12 5v14M5 12h14"/></svg>'}
        </div>`;
    const topControls = `<div style="display:flex;gap:8px;align-items:center;">${favoriteButtonTemplate(property)}${compareCheckbox}</div>`;

    // Completed vs. still-building vs. no known date: a small coloured label beside the area, under the price.
    const isCompleted = isCompletedProperty(property);
    const buildStatus = isCompleted ? 'Completed' : (property.completion_date ? 'In progress' : 'Timeline TBA');
    const statusClass = isCompleted ? 'done' : (property.completion_date ? 'building' : 'tba');
    // Staff-only: needs_review only ever arrives in the payload for employee
    // viewers (see build_property_payload), so window.isInternalUser is a
    // belt-and-suspenders check, not the only gate.
    const reviewBadge = (window.isInternalUser && property.needs_review)
        ? `<span class="review-flag" title="Needs review · last reviewed: ${property.last_reviewed_at || 'never'}"><i class="fas fa-flag"></i></span>`
        : '';

    // Curated flags from Airtable. A card shows one tag on its photo: the
    // first that applies, in this order. Fast-selling is a tag only (no row).
    const FLAG_TAGS = [
        ['is_sold_out', 'sold', 'Sold Out'],
        ['is_top_pick', 'pick', 'CW Top Pick'],
        ['is_fast_selling', 'fast', 'Selling Fast'],
    ];
    const tag = FLAG_TAGS.find(([flag]) => flag !== skipTag && property[flag]);
    const flagTag = tag ? `<span class="status-v2 ${tag[1]}"><span class="dot"></span>${tag[2]}</span>` : '';
    const hasReason = property.is_top_pick && (property.top_pick_reason || '').trim();
    // The adviser's note sits on the photo: a small chip, and the note itself
    // opens over the photo, so the card keeps its height. Text is set below
    // with textContent, never as HTML.
    const reasonBlock = hasReason ? `
            <button type="button" class="pick-why" aria-expanded="false">
                <svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l2.9 6.3 6.9.8-5.1 4.7 1.4 6.8L12 17.2 5.9 20.6l1.4-6.8L2.2 9.1l6.9-.8z"/></svg>
                <span>Why we picked it</span>
            </button>
            <div class="pick-note" hidden>
                <div class="pick-note-label">Why we picked it</div>
                <p class="pick-note-text"></p>
            </div>` : '';

    if (rail) { card.style.width = width + "px"; card.style.flex = "0 0 " + width + "px"; }

    // All cards use the split (CardB) layout: image with save/compare controls,
    // then a white panel with area title, price, name, and the agent contact row.
    card.className = "card-split group" + (rail ? " flex-shrink-0" : "");
    card.innerHTML = `
        <div class="card-img-wrap">
            <img src="${property.thumbnail}" alt="${property.name}" class="card-img" loading="lazy" />
            <div class="card-top">
                <div style="display:flex;flex-direction:column;gap:4px;align-items:flex-start;">
                    ${flagTag}
                </div>
                ${topControls}
            </div>
            ${reviewBadge ? `<div class="card-review">${reviewBadge}</div>` : ''}
            ${reasonBlock}
        </div>
        <div class="card-info">
            <div class="card-title">${property.name}</div>
            <div class="card-price">${formatCurrency(minConfig.price)}</div>
            <div class="card-subtitle">${neighborhood || property.location || ''}${(neighborhood || property.location) ? ' · ' : ''}<span class="card-status ${statusClass}"><span class="dot"></span>${buildStatus}</span></div>
            ${agentRowTemplate(property)}
        </div>`;

    // "Why we picked it": hover (or tap, on touch screens) shows the note over the photo.
    const whyChip = card.querySelector('.pick-why');
    if (whyChip) {
        const note = card.querySelector('.pick-note');
        note.querySelector('.pick-note-text').textContent = property.top_pick_reason.trim();
        const setOpen = (open) => {
            note.hidden = !open;
            whyChip.setAttribute('aria-expanded', String(open));
        };
        whyChip.addEventListener('click', (e) => { e.stopPropagation(); setOpen(note.hidden); });
        note.addEventListener('click', (e) => { e.stopPropagation(); setOpen(false); });
        if (window.matchMedia('(hover: hover)').matches) {
            whyChip.addEventListener('mouseenter', () => setOpen(true));
            card.querySelector('.card-img-wrap').addEventListener('mouseleave', () => setOpen(false));
        }
        whyChip.addEventListener('keydown', (e) => { if (e.key === 'Escape') setOpen(false); });
    }

    // Add event listeners — ignore clicks on the compare checkbox, agent contact links and the Top Pick note.
    card.addEventListener("click", (e) => {
        if (!e.target.closest('.compare-checkbox') && !e.target.closest('.agent-action') && !e.target.closest('.pick-why') && !e.target.closest('.pick-note')) {
            openModal(property);
        }
    });

    // Handle checkbox click
    const checkbox = card.querySelector('.compare-checkbox');
    checkbox.addEventListener('click', (e) => {
        e.stopPropagation();
        togglePropertySelection(property.id);
    });
    checkbox.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            e.stopPropagation();
            togglePropertySelection(property.id);
        }
    });

    const favoriteButton = card.querySelector('.favorite-toggle');
    if (favoriteButton) {
        favoriteButton.addEventListener('click', (e) => {
            e.stopPropagation();
            handleFavoriteToggle(property.id);
        });
    }

    return card;
};

const CURATED_RAILS = [
    { flag: 'is_top_pick', title: 'CW Top Picks', note: 'rated most highly by our advisers' },
    { flag: 'is_sold_out', title: 'Sold Out', note: 'ask about secondary-market units' },
    { test: prop => isCompletedProperty(prop), title: 'Completed', note: 'delivered and ready to view' },
];

const renderCards = () => {
    const filteredProperties = getFilteredProperties();
    const locationSections = document.getElementById("locationSections");
    locationSections.innerHTML = "";

    if (!filteredProperties.length) {
        locationSections.innerHTML = `<div style="border-radius: var(--r-lg); border: 1px solid var(--slate-200); background: rgba(255,255,255,0.6); padding: 40px; text-align: center; color: var(--slate-600);">
            No properties match your filters. Try adjusting your search criteria.
        </div>`;
        updateStats([]);
        document.getElementById("portfolioCount").textContent = "0 properties";
        renderActiveLocationView();
        return;
    }

    // Curated rails (flags synced from Airtable) sit above the location rails
    // and respect the active filters like everything else on the page.
    CURATED_RAILS.forEach(({ flag, test, title, note }) => {
        const picks = filteredProperties.filter(test || (prop => prop[flag]));
        if (!picks.length) return;
        const section = document.createElement("div");
        section.className = "space-y-4";
        const header = document.createElement("div");
        header.style.marginBottom = "14px";
        header.innerHTML = `
            <div class="eyebrow ink" style="font-size: 11.5px;">${title}</div>
            <div style="font-size: 13px; color: var(--slate-500); margin-top: 2px;">${picks.length} ${picks.length === 1 ? 'listing' : 'listings'} · ${note}</div>`;
        const rail = document.createElement("div");
        rail.className = "flex gap-3 sm:gap-4 overflow-x-auto pb-4 no-scroll";
        rail.style.padding = "4px 0 4px";
        rail.style.maxWidth = "100%";
        picks.forEach(prop => {
            const card = createPropertyCard(prop, { variant: 'split', rail: true, skipTag: flag });
            card.classList.add("snap-start");
            rail.appendChild(card);
        });
        section.appendChild(header);
        section.appendChild(rail);
        locationSections.appendChild(section);
    });

    // Group properties by location
    const byLocation = {};
    filteredProperties.forEach(prop => {
        const loc = prop.location || 'Other Locations';
        if (!byLocation[loc]) byLocation[loc] = [];
        byLocation[loc].push(prop);
    });

    // Render each location section in a fixed location priority
    // (Ikoyi → Victoria Island → Lekki Phase 1 → Lekki), then any others.
    const LOCATION_ORDER = ['Ikoyi', 'Victoria Island', 'Lekki Phase 1', 'Lekki'];
    const locationRank = loc => {
        const i = LOCATION_ORDER.indexOf(loc);
        return i === -1 ? LOCATION_ORDER.length : i;
    };
    Object.keys(byLocation).sort((a, b) => {
        const ra = locationRank(a), rb = locationRank(b);
        return ra !== rb ? ra - rb : a.localeCompare(b);
    }).forEach(location => {
        const locationProps = byLocation[location];
        // Each location's rail only ever renders its first 10 (see the
        // slice below) with the rest behind "View all" — so a property
        // needing review can go unseen for weeks if it isn't naturally among
        // the newest 10. Float it to the front instead, staff-only, so the
        // card badge actually gets seen without an extra click.
        if (window.isInternalUser) {
            locationProps.sort((a, b) => (a.needs_review === b.needs_review) ? 0 : (a.needs_review ? -1 : 1));
        }
        const section = document.createElement("div");
        section.className = "space-y-4";

        // "from" price for the location subtitle (cheapest non-zero config).
        const locMinPrice = Math.min(...locationProps.flatMap(p => p.configurations.map(c => c.price).filter(v => v > 0)));
        const fromLabel = Number.isFinite(locMinPrice) ? ` · from ${formatCurrency(locMinPrice)}` : '';

        const header = document.createElement("div");
        header.className = "flex items-center justify-between";
        header.style.padding = "0";
        header.style.marginBottom = "14px";
        header.innerHTML = `
            <div>
                <div class="eyebrow ink" style="font-size: 11.5px;">Properties in ${location}</div>
                <div style="font-size: 13px; color: var(--slate-500); margin-top: 2px;">${locationProps.length} ${locationProps.length === 1 ? 'listing' : 'listings'}${fromLabel}</div>
            </div>
            <button class="view-all-btn" style="color: var(--navy); font-size: 13.5px; font-weight: 500; display: inline-flex; align-items: center; gap: 6px; cursor: pointer; background: none; border: none;" data-location="${location}">
                View all <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>
            </button>
        `;

        const scrollContainer = document.createElement("div");
        scrollContainer.className = "flex gap-3 sm:gap-4 overflow-x-auto pb-4 no-scroll";
        scrollContainer.style.padding = "4px 0 4px";
        scrollContainer.style.maxWidth = "100%";

        // Show first 10 properties in horizontal scroll.
        // First card in each row is the editorial overlay (CardA); rest are split (CardB).
        locationProps.slice(0, 10).forEach((prop, i) => {
            const card = createPropertyCard(prop, { variant: 'split', rail: true });
            card.classList.add("snap-start");
            scrollContainer.appendChild(card);
        });

        section.appendChild(header);
        section.appendChild(scrollContainer);
        locationSections.appendChild(section);
    });

    // Add click listeners for "View All" buttons
    document.querySelectorAll('.view-all-btn').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const location = e.currentTarget.getAttribute('data-location');
            showLocationViewAll(location, byLocation[location]);
        });
    });

    document.getElementById("portfolioCount").textContent = `${filteredProperties.length} properties`;
    updateStats(filteredProperties);
    renderActiveLocationView();
};

// Compact naira for stat displays (₦200M, ₦2.2B).
const compactNaira = (v) => {
    if (!v) return 'N/A';
    if (v >= 1e12) return '₦' + (v / 1e12).toFixed(1).replace(/\.0$/, '') + 'T';
    if (v >= 1e9) return '₦' + (v / 1e9).toFixed(1).replace(/\.0$/, '') + 'B';
    if (v >= 1e6) return '₦' + Math.round(v / 1e6) + 'M';
    return formatCurrency(v);
};

// Plausible bedroom values only — filters out data-entry outliers (e.g. 56).
const bedroomValues = (configs) => (configs || [])
    .map(c => c.bedrooms)
    .filter(b => Number.isFinite(b) && b > 0 && b <= 12);
const propMaxBed = (p) => { const v = bedroomValues(p.configurations); return v.length ? Math.max(...v) : 0; };
const propMinPrice = (p) => { const pr = (p.configurations || []).map(c => c.price).filter(v => v > 0); return pr.length ? Math.min(...pr) : 0; };

let viewAllGroupBy = 'none';
let viewAllCurrent = [];

const bannerStat = (value, label) =>
    `<div><div class="serif-display" style="font-size: 24px; line-height: 1; color:#fff;">${value}</div>
     <div style="font-family: var(--font-mono); font-size: 9.5px; letter-spacing: 0.16em; text-transform: uppercase; color: rgba(255,255,255,0.8); margin-top: 4px;">${label}</div></div>`;

const renderViewAllBanner = (location, properties) => {
    const hero = properties.find(p => p.luxury_status === 'luxurious') || properties[0] || {};
    const allConfigs = properties.flatMap(p => p.configurations || []);
    const prices = allConfigs.map(c => c.price).filter(v => v > 0);
    const minP = prices.length ? Math.min(...prices) : 0;
    const maxP = prices.length ? Math.max(...prices) : 0;
    const beds = bedroomValues(allConfigs);
    const bedsLabel = !beds.length ? 'N/A'
        : Math.min(...beds) === Math.max(...beds) ? `${Math.min(...beds)}`
        : `${Math.min(...beds)}–${Math.max(...beds)}`;
    const sep = '<div class="banner-sep" style="width:1px; height:30px; background:rgba(255,255,255,0.25);"></div>';
    document.getElementById('locationViewAllBanner').innerHTML = `
        <div style="position:absolute; inset:0; background:url('${hero.thumbnail || ''}') center/cover, var(--slate-200);"></div>
        <div style="position:absolute; inset:0; background:linear-gradient(180deg, rgba(20,24,46,0.25) 0%, rgba(20,24,46,0.55) 55%, rgba(20,24,46,0.9) 100%);"></div>
        <div style="position:absolute; left:28px; right:28px; bottom:24px; color:#fff; display:flex; justify-content:space-between; align-items:flex-end; flex-wrap:wrap; gap:18px;">
            <div>
                <div class="eyebrow" style="color:rgba(255,255,255,0.85); margin-bottom:6px;">● Now viewing</div>
                <div class="serif-display" style="font-size:clamp(34px,6vw,56px); line-height:1;">${location}</div>
            </div>
            <div style="display:flex; gap:22px; align-items:center; flex-wrap:wrap;">
                ${bannerStat(properties.length, properties.length === 1 ? 'listing' : 'listings')}
                ${sep}${bannerStat(compactNaira(minP), 'from')}
                ${sep}${bannerStat(compactNaira(maxP), 'up to')}
                ${sep}${bannerStat(bedsLabel, 'beds')}
            </div>
        </div>`;
};

// Split a location's listings into labelled groups for the chosen criterion.
const groupViewAll = (properties, mode) => {
    if (mode === 'bedrooms') {
        const buckets = [
            { label: 'Studio & 1 Bedroom', test: b => b <= 1 },
            { label: '2–3 Bedrooms', test: b => b >= 2 && b <= 3 },
            { label: '4+ Bedrooms', test: b => b >= 4 },
        ];
        return buckets
            .map(bk => ({ label: bk.label, items: properties.filter(p => bk.test(propMaxBed(p))) }))
            .filter(g => g.items.length);
    }
    if (mode === 'status') {
        const isReady = p => p.completion_date && new Date(p.completion_date) <= new Date();
        return [
            { label: 'Ready / Available', items: properties.filter(isReady) },
            { label: 'Under Construction', items: properties.filter(p => !isReady(p)) },
        ].filter(g => g.items.length);
    }
    if (mode === 'price') {
        const bands = [
            { label: 'Under ₦200M', test: v => v > 0 && v < 2e8 },
            { label: '₦200M – ₦500M', test: v => v >= 2e8 && v < 5e8 },
            { label: '₦500M – ₦1B', test: v => v >= 5e8 && v < 1e9 },
            { label: '₦1B and above', test: v => v >= 1e9 },
            { label: 'Price on request', test: v => !v },
        ];
        return bands
            .map(bd => ({ label: bd.label, items: properties.filter(p => bd.test(propMinPrice(p))) }))
            .filter(g => g.items.length);
    }
    return [{ label: null, items: properties }];
};

const renderViewAllGrid = (properties) => {
    const grid = document.getElementById('locationViewAllGrid');
    grid.innerHTML = '';
    groupViewAll(properties, viewAllGroupBy).forEach(group => {
        const section = document.createElement('div');
        section.style.marginBottom = '34px';
        if (group.label) {
            const header = document.createElement('div');
            header.style.cssText = 'display:flex; align-items:baseline; gap:10px; margin-bottom:16px; padding-bottom:10px; border-bottom:1px solid var(--slate-200);';
            header.innerHTML = `<span class="eyebrow ink" style="font-size:12px;">${group.label}</span>
                <span style="font-size:13px; color:var(--slate-500);">${group.items.length} ${group.items.length === 1 ? 'listing' : 'listings'}</span>`;
            section.appendChild(header);
        }
        const row = document.createElement('div');
        row.className = 'view-all-row flex flex-wrap gap-5 sm:gap-7';
        row.style.justifyContent = viewAllGroupBy === 'none' ? 'center' : 'flex-start';
        group.items.forEach(property => {
            const card = createPropertyCard(property, { variant: 'split', rail: true, width: 210 });
            card.classList.add('fade-enter');
            row.appendChild(card);
            requestAnimationFrame(() => card.classList.add('fade-enter-active'));
        });
        section.appendChild(row);
        grid.appendChild(section);
    });
};

const hideLocationViewAll = () => {
    document.getElementById("locationViewAll").classList.add("hidden");
    document.getElementById("locationSections").classList.remove("hidden");
    locationViewState = { active: false, location: null, propertyIds: [] };
};

const showLocationViewAll = (location, properties) => {
    // Give "View all" its own history entry so the browser Back button returns
    // to the rails instead of leaving the portfolio altogether.
    if (!locationViewState.active && cwHistoryState() !== 'viewall') {
        history.pushState({ cw: 'viewall' }, '');
    }
    locationViewState = {
        active: true,
        location,
        propertyIds: properties.map(prop => prop.id)
    };
    document.getElementById("locationSections").classList.add("hidden");
    document.getElementById("locationViewAll").classList.remove("hidden");
    renderViewAllBanner(location, properties);
    const countEl = document.getElementById('locationViewAllCount');
    if (countEl) countEl.textContent = `${properties.length} ${properties.length === 1 ? 'property' : 'properties'} in ${location}`;
    viewAllCurrent = properties;
    renderViewAllGrid(properties);
};

document.getElementById("backToLocations").addEventListener("click", () => {
    if (cwHistoryState() === 'viewall') { history.back(); return; }  // popstate hides it
    hideLocationViewAll();
});

// Re-render the view-all grid when the "Group by" criterion changes.
document.getElementById("viewAllGroupBy")?.addEventListener("change", (e) => {
    viewAllGroupBy = e.target.value;
    renderViewAllGrid(viewAllCurrent);
});

const renderActiveLocationView = () => {
    if (!locationViewState.active) return;
    // Re-derive from the filtered set (not the full list), so filters keep
    // applying while a location's "View all" grid is open.
    const activeProperties = getFilteredProperties().filter(
        prop => (prop.location || 'Other Locations') === locationViewState.location
    );
    if (!activeProperties.length) {
        locationViewState = { active: false, location: null, propertyIds: [] };
        document.getElementById("locationViewAll").classList.add("hidden");
        document.getElementById("locationSections").classList.remove("hidden");
        return;
    }
    showLocationViewAll(locationViewState.location, activeProperties);
};

const handleMarkReviewed = async (propertyId) => {
    const btn = document.getElementById('markReviewedBtn');
    const notice = document.getElementById('modalReviewNotice');
    if (btn) { btn.disabled = true; btn.textContent = 'Marking…'; }

    try {
        const response = await fetch(`/api/properties/${propertyId}/mark-reviewed/`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken(),
            },
            body: JSON.stringify({}),
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.error || 'Failed to mark as reviewed');

        // Patch local state so the badge disappears immediately, on the card
        // grid and the hero, without needing a page reload.
        const reviewedDate = data.last_reviewed_at ? data.last_reviewed_at.slice(0, 10) : '';
        [properties.find(p => p.id === propertyId), selectedProperty?.id === propertyId ? selectedProperty : null]
            .forEach(p => { if (p) { p.needs_review = false; p.last_reviewed_at = reviewedDate; } });

        // Repaint the notice green as an immediate "done" confirmation,
        // rather than just hiding it — the small persistent "Reviewed" badge
        // (modalReviewedBadge) is what shows on a later visit, via openModal.
        if (notice) {
            notice.style.background = '#E7F6EF';
            notice.style.borderColor = '#BFE8D3';
            const icon = notice.querySelector('i');
            if (icon) { icon.className = 'fas fa-check'; icon.style.color = '#1F7A4D'; }
            const text = document.getElementById('modalReviewText');
            if (text) { text.textContent = 'Marked as reviewed'; text.style.color = '#1F7A4D'; }
            if (btn) btn.classList.add('hidden');
        }
        renderCards();
        populateHero();
    } catch (error) {
        console.error('Error marking property reviewed:', error);
        alert(error.message || 'Error marking property reviewed. Please try again.');
        if (btn) { btn.disabled = false; btn.textContent = 'Mark reviewed'; }
    }
};

// These staff-only boxes set their own `display` inline (for flex layout),
// which beats the `.hidden{display:none}` class on specificity no matter
// which one is applied last — so toggling the class alone never actually
// hides them. Set `.style.display` directly instead; the class stays too,
// for semantics, but the inline style is what the browser actually obeys.
const setBoxHidden = (el, hide, visibleDisplay) => {
    if (!el) return;
    el.classList.toggle('hidden', hide);
    el.style.display = hide ? 'none' : visibleDisplay;
};

const wireFeaturedControl = (propertyId, isFeatured) => {
    const text = document.getElementById('modalFeaturedText');
    const btn = document.getElementById('toggleFeaturedBtn');
    if (text) text.textContent = isFeatured ? 'Featured on homepage' : 'Not featured';
    if (btn) {
        btn.disabled = false;
        btn.textContent = isFeatured ? 'Remove featured' : 'Set as featured';
        btn.onclick = () => handleSetFeatured(propertyId, !isFeatured);
    }
};

const handleSetFeatured = async (propertyId, featured) => {
    const btn = document.getElementById('toggleFeaturedBtn');
    if (btn) { btn.disabled = true; btn.textContent = featured ? 'Setting…' : 'Removing…'; }

    try {
        const response = await fetch(`/api/properties/${propertyId}/set-featured/`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken(),
            },
            body: JSON.stringify({ featured }),
        });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.error || 'Failed to update featured status');

        // Patch local state: this property's new status, plus whichever
        // property previously held the flag and just lost it — the backend
        // already unset it in the DB (Property.save() only allows one at a
        // time), this just keeps in-page cards/hero from going stale until
        // the next reload.
        properties.forEach(p => {
            if (p.id === propertyId) p.is_featured = data.is_featured;
            else if (data.previous_featured_id && p.id === data.previous_featured_id) p.is_featured = false;
        });
        if (selectedProperty && selectedProperty.id === propertyId) selectedProperty.is_featured = data.is_featured;

        wireFeaturedControl(propertyId, data.is_featured);
        renderCards();
        populateHero();
    } catch (error) {
        console.error('Error updating featured status:', error);
        alert(error.message || 'Error updating featured status. Please try again.');
        const current = properties.find(p => p.id === propertyId);
        wireFeaturedControl(propertyId, current ? current.is_featured : !featured);
    }
};

const handleFavoriteToggle = async (propertyId) => {
    const previousState = favoritePropertyIds.has(propertyId);
    const upcomingState = !previousState;
    const buttons = document.querySelectorAll(`.favorite-toggle[data-property-id="${propertyId}"]`);

    buttons.forEach(button => {
        button.disabled = true;
        updateFavoriteButtonVisual(button, upcomingState);
    });

    applyFavoriteState(propertyId, upcomingState);

    try {
        const response = await fetch(favoriteEndpoint(propertyId), {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken(),
            },
            body: JSON.stringify({}),
        });

        const data = await response.json();

        if (!response.ok || !data.success) {
            throw new Error(data.error || 'Failed to update favourite');
        }

        applyFavoriteState(propertyId, data.is_favorite);
        buttons.forEach(button => updateFavoriteButtonVisual(button, data.is_favorite));

        if (!data.is_favorite && isFavoritesPage) {
            const propertyIndex = properties.findIndex(p => p.id === propertyId);
            if (propertyIndex !== -1) {
                properties.splice(propertyIndex, 1);
            }
            if (locationViewState.propertyIds && locationViewState.propertyIds.length) {
                locationViewState.propertyIds = locationViewState.propertyIds.filter(id => id !== propertyId);
            }
            selectedForComparison.delete(propertyId);
            updateCompareButton();
        }
    } catch (error) {
        console.error('Favourite toggle failed:', error);
        applyFavoriteState(propertyId, previousState);
        buttons.forEach(button => updateFavoriteButtonVisual(button, previousState));
        alert('Could not update favourite. Please try again.');
    } finally {
        buttons.forEach(button => (button.disabled = false));
        renderCards();
    }
};

const updateCarouselDots = (images) => {
    const dots = document.getElementById("carouselDots");
    dots.innerHTML = images.map((_, index) =>
        `<span style="flex:1;height:5px;border-radius:3px;background:${index === carouselIndex ? 'white' : 'rgba(255,255,255,0.35)'};"></span>`
    ).join("");
};

const openModal = (property) => {
    selectedProperty = property;
    carouselIndex = 0;

    // Reset enquiry form state for every new property
    const panel = document.getElementById('enquiryFormPanel');
    const form = document.getElementById('enquiryForm');
    const success = document.getElementById('enquirySuccess');
    if (panel) panel.classList.add('hidden');
    if (form) { form.reset(); form.classList.remove('hidden'); }
    if (success) success.classList.add('hidden');
    document.querySelectorAll('.enq-error').forEach(el => { el.classList.add('hidden'); el.textContent = ''; });
    const genErr = document.getElementById('enqGeneralError');
    if (genErr) genErr.classList.add('hidden');
    const btn = document.getElementById('enqSubmitBtn');
    if (btn) { btn.disabled = false; btn.textContent = 'Send Enquiry'; }

    const addressParts = property.address.split(',');
    const city = addressParts[addressParts.length - 2]?.trim() || '';
    const state = addressParts[addressParts.length - 1]?.trim() || '';

    document.getElementById("modalCity").textContent = `${city}, ${state}`;
    document.getElementById("modalTitle").textContent = property.name;
    document.getElementById("modalDescription").textContent = property.description;

    const minConfig = property.configurations.reduce((min, c) => c.price < min.price ? c : min);
    document.getElementById("modalPrice").textContent = formatCurrency(minConfig.price);
    document.getElementById("modalCompletionDate").textContent = `Completion: ${new Date(property.completion_date).toLocaleDateString()}`;

    // CW Top Pick note, above the description. Built here so both portfolio
    // templates get it without their own markup.
    const descriptionEl = document.getElementById("modalDescription");
    if (descriptionEl) {
        let pickNote = document.getElementById("modalPickNote");
        const reason = property.is_top_pick ? (property.top_pick_reason || '').trim() : '';
        if (reason && !pickNote) {
            pickNote = document.createElement('div');
            pickNote.id = "modalPickNote";
            pickNote.className = "modal-pick-note";
            pickNote.innerHTML = '<div class="modal-pick-label">CW Top Pick · why we picked it</div><p></p>';
            descriptionEl.parentNode.insertBefore(pickNote, descriptionEl);
        }
        if (pickNote) {
            pickNote.hidden = !reason;
            pickNote.querySelector('p').textContent = reason;
        }
    }

    const isCompleted = isCompletedProperty(property);
    const statusClass = isCompleted ? statusStyles.completed : statusStyles.in_progress;
    document.getElementById("modalStatusBadge").className = `status-v2 ${isCompleted ? 'available' : 'progress'}`;
    document.getElementById("modalStatusBadge").innerHTML = `<span class="dot"></span>${isCompleted ? 'Completed' : 'In Progress'}`;

    // Staff-only review reminder — needs_review/last_reviewed_at only ever
    // arrive truthy for an employee viewer's own payload (see
    // build_property_payload), so this can't surface for a client even if
    // window.isInternalUser were spoofed.
    const reviewNotice = document.getElementById('modalReviewNotice');
    const reviewedBadge = document.getElementById('modalReviewedBadge');
    if (reviewNotice) {
        // A previous visit's "Mark reviewed" click repaints this box green
        // in place (see handleMarkReviewed) — reset it to its default "due"
        // look every time the modal opens, so a genuinely overdue property
        // doesn't inherit stale green styling.
        reviewNotice.style.background = '#FDECEC';
        reviewNotice.style.borderColor = '#F6D2D2';
        const icon = reviewNotice.querySelector('i');
        if (icon) { icon.className = 'fas fa-triangle-exclamation'; icon.style.color = '#B4232A'; }
        const textEl = document.getElementById('modalReviewText');
        if (textEl) textEl.style.color = '#B4232A';
        const reviewBtn = document.getElementById('markReviewedBtn');
        if (reviewBtn) reviewBtn.classList.remove('hidden');

        if (window.isInternalUser && property.needs_review) {
            setBoxHidden(reviewNotice, false, 'flex');
            if (textEl) textEl.textContent = `Needs review · last reviewed: ${property.last_reviewed_at || 'never'}`;
            if (reviewBtn) {
                reviewBtn.disabled = false;
                reviewBtn.textContent = 'Mark reviewed';
                reviewBtn.onclick = () => handleMarkReviewed(property.id);
            }
            setBoxHidden(reviewedBadge, true, 'inline-flex');
        } else {
            setBoxHidden(reviewNotice, true, 'flex');
            if (reviewedBadge) {
                if (window.isInternalUser && property.last_reviewed_at) {
                    setBoxHidden(reviewedBadge, false, 'inline-flex');
                    const reviewedText = document.getElementById('modalReviewedText');
                    if (reviewedText) reviewedText.textContent = `Reviewed · ${property.last_reviewed_at}`;
                } else {
                    setBoxHidden(reviewedBadge, true, 'inline-flex');
                }
            }
        }
    }

    // Staff-only: pin/unpin this property as the site's one featured
    // listing. is_featured is already public data (every viewer's payload
    // includes it — it's what drives the hero/index card already); only
    // the ability to change it is gated here.
    const featuredControl = document.getElementById('modalFeaturedControl');
    if (featuredControl) {
        setBoxHidden(featuredControl, !window.isInternalUser, 'flex');
        if (window.isInternalUser) wireFeaturedControl(property.id, property.is_featured);
    }

    const metaParts = [
        `<span style="display:inline-flex;align-items:center;gap:6px;"><svg width="14" height="14" viewBox="0 0 24 24" fill="rgba(255,255,255,0.85)" stroke="none"><path d="M12 22s7-6.13 7-12a7 7 0 1 0-14 0c0 5.87 7 12 7 12z"/><circle cx="12" cy="10" r="2.5" fill="white"/></svg> <span style="font-size:13px;">${property.address}</span></span>`
    ];
    if (property.contact_name) {
        metaParts.push(`<span style="display:inline-flex;align-items:center;gap:6px;"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="rgba(255,255,255,0.85)" stroke-width="1.6"><circle cx="12" cy="8" r="4"/><path d="M4 21v-1a6 6 0 0 1 12 0v1"/></svg> <span style="font-size:13px;">${property.contact_name}</span></span>`);
    }
    if (property.contact_phone) {
        metaParts.push(`<span style="display:inline-flex;align-items:center;gap:6px;"><svg width="14" height="14" viewBox="0 0 24 24" fill="rgba(255,255,255,0.85)" stroke="none"><path d="M20 15.5c-1.25 0-2.45-.2-3.57-.57a1 1 0 0 0-1.02.24l-2.2 2.2a15.05 15.05 0 0 1-6.59-6.59l2.2-2.2a1 1 0 0 0 .24-1.02A11.5 11.5 0 0 1 8.5 4a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1c0 9.39 7.61 17 17 17a1 1 0 0 0 1-1v-3.5a1 1 0 0 0-1-1z"/></svg> <span style="font-size:13px;">${property.contact_phone}</span></span>`);
    }
    document.getElementById("modalMeta").innerHTML = metaParts.join('');

    document.getElementById("modalConfigurations").innerHTML = property.configurations.map(config => `
        <div class="config-row ${config.is_available ? '' : 'sold-out'}">
            <div>
                <div style="font-weight:600;font-size:14.5px;">${config.type}</div>
                <div style="font-size:12.5px;color:var(--slate-500);font-family:var(--font-mono);margin-top:2px;">
                    ${config.bedrooms} bd · ${config.bathrooms} ba · ${formatNumber(config.square_footage)} sqm
                </div>
            </div>
            <div style="text-align:right;">
                <div style="font-weight:600;font-size:14px;color:${config.is_available ? 'var(--coral-700)' : 'var(--slate-400)'};font-variant-numeric:tabular-nums;">
                    ${formatCurrency(config.price)}</div>
                    <p class="text-[10px] sm:text-xs ${config.is_available ? 'text-emerald-600' : 'text-slate-400'}">${config.is_available ? ' Available' : 'Sold Out'}</p>
                </div>
            </div>
        </div>
    `).join('');

    document.getElementById("modalAmenities").innerHTML = property.amenities.map(amenity => `
        <div class="amenity-chip">
            <span class="amenity-icon">${amenity.icon}</span>
            <div style="flex:1;min-width:0;">
                <div style="font-weight:500;font-size:13px;">${amenity.name}</div>
                <div style="font-size:11px;color:var(--slate-500);">${amenity.description}</div>
            </div>
        </div>
    `).join('');

    // Show/hide progress section based on whether there are progress updates
    const progressSection = document.getElementById("progressSection");
    if (property.progress && property.progress.length > 0) {
        progressSection.classList.remove("hidden");
        document.getElementById("modalProgress").innerHTML = property.progress.map(progress => `
            <div style="background:white;border:1px solid var(--slate-200);border-radius:var(--r-md);padding:16px 18px;">
                <div style="display:flex;justify-content:space-between;align-items:baseline;">
                    <div style="font-weight:600;font-size:14px;">${progress.stage}</div>
                    <div style="font-family:var(--font-mono);font-size:13px;color:var(--coral);">${progress.progress_percentage}%</div>
                </div>
                <div class="progress-bar-v2" style="margin-top:10px;">
                    <div class="fill" style="width: ${progress.progress_percentage}%"></div>
                </div>
                <div style="display:flex;justify-content:space-between;margin-top:10px;font-size:12.5px;">
                    <span style="color:var(--slate-600);">${progress.description}</span>
                    <span style="color:var(--slate-400);font-family:var(--font-mono);">${new Date(progress.update_date).toLocaleDateString()}</span>
                </div>
                ${progress.images && progress.images.length > 0 ? `
                    <div class="flex gap-2 overflow-x-auto pb-2 no-scroll" style="margin-top:10px;">
                        ${progress.images.map(img => `
                            <img src="${img.image}" alt="${img.caption || 'Progress update image'}" style="height:80px;width:auto;border-radius:var(--r-sm);object-fit:cover;flex-shrink:0;border:1px solid var(--slate-200);" />
                        `).join('')}
                    </div>
                ` : ''}
            </div>
        `).join('');
    } else {
        progressSection.classList.add("hidden");
    }

    document.getElementById("carouselImage").src = property.images[carouselIndex].image;
    updateCarouselDots(property.images);

    const modal = document.getElementById("propertyModal");
    modal.classList.remove("hidden");
    modal.classList.add("flex", "modal-open");
    // Prevent body scroll when modal is open
    document.body.style.overflow = 'hidden';
    if (cwHistoryState() !== 'modal') history.pushState({ cw: 'modal' }, '');
    logPropertyView(property.id);
};

// Tell the CRM a client opened this listing (staff views aren't recorded).
const logPropertyView = (propertyId) => {
    if (window.isInternalUser) return;
    fetch('/crm/track/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken() },
        body: JSON.stringify({ property_id: propertyId }),
        keepalive: true,
    }).catch(() => {});
};

const closeModal = () => {
    if (cwHistoryState() === 'modal') { history.back(); return; }  // popstate hides it
    hidePropertyModal();
};

const hidePropertyModal = () => {
    selectedProperty = null;
    const modal = document.getElementById("propertyModal");
    modal.classList.add("hidden");
    modal.classList.remove("flex", "modal-open");
    // Restore body scroll when modal is closed
    document.body.style.overflow = '';
};

const updatePriceLabel = () => {
    document.getElementById("priceRangeLabel").textContent =
        `${formatCurrency(filters.priceRange[0])} - ${formatCurrency(filters.priceRange[1])}`;
};

const updateSqftLabel = () => {
    document.getElementById("sqftRangeLabel").textContent =
        `${formatNumber(filters.sqftRange[0])} - ${formatNumber(filters.sqftRange[1])} sqm`;
};

const initFilters = () => {
    // Populate year dropdown from available years
    const yearSelect = document.getElementById("completionYearSelect");
    const availableYears = new Set();
    filterRanges.quarter_year_options.forEach(option => {
        const year = option.split(' ')[1]; // Extract year from "Q1 2027"
        availableYears.add(year);
    });
    Array.from(availableYears).sort().forEach(year => {
        const optionEl = document.createElement('option');
        optionEl.value = year;
        optionEl.textContent = year;
        yearSelect.appendChild(optionEl);
    });

    // Toggle filter bar via the navy "Filters" button.
    document.getElementById('toggleFilters').addEventListener('click', toggleFilterBar);
    // v3 segmented pills (Where/Listing/Type/Beds) are visual stand-ins that open the
    // full filter panel; real filtering still happens through the panel controls.
    document.querySelectorAll('.seg-pill').forEach(pill => {
        pill.addEventListener('click', () => { if (!filtersVisible) toggleFilterBar(); });
    });

    // Search
    document.getElementById("searchInput").addEventListener("input", (e) => {
        filters.search = e.target.value;
        updateActiveFilterCount();
        renderCards();
    });

    // Bedrooms
    document.getElementById("bedroomsSelect").addEventListener("change", (e) => {
        filters.bedrooms = e.target.value;
        updateActiveFilterCount();
        renderCards();
    });

    // Location (available in the temp2 preview).
    const locationSelect = document.getElementById('locationSelect');
    if (locationSelect) {
        const locations = [...new Set(properties.map(property => property.location).filter(Boolean))].sort();
        locations.forEach(location => {
            const option = document.createElement('option');
            option.value = location;
            option.textContent = location;
            locationSelect.appendChild(option);
        });
        locationSelect.addEventListener('change', event => {
            filters.location = event.target.value;
            updateActiveFilterCount();
            renderCards();
        });
    }

    // Sub-neighborhood (Banana Island, Old Ikoyi, Parkview, Eko Atlantic, ...)
    const neighborhoodSelect = document.getElementById('neighborhoodSelect');
    if (neighborhoodSelect) {
        const neighborhoods = [...new Set(properties.map(property => property.neighborhood).filter(Boolean))].sort();
        neighborhoods.forEach(neighborhood => {
            const option = document.createElement('option');
            option.value = neighborhood;
            option.textContent = neighborhood;
            neighborhoodSelect.appendChild(option);
        });
        neighborhoodSelect.addEventListener('change', event => {
            filters.neighborhood = event.target.value;
            updateActiveFilterCount();
            renderCards();
        });
    }

    // Waterfront only
    const waterfrontCheckbox = document.getElementById('waterfrontOnlyCheckbox');
    if (waterfrontCheckbox) {
        waterfrontCheckbox.addEventListener('change', event => {
            filters.waterfrontOnly = event.target.checked;
            updateActiveFilterCount();
            renderCards();
        });
    }

    // Completion Quarter
    document.getElementById("completionQuarterSelect").addEventListener("change", (e) => {
        filters.completionQuarter = e.target.value;
        updateActiveFilterCount();
        renderCards();
    });

    // Completion Year
    document.getElementById("completionYearSelect").addEventListener("change", (e) => {
        filters.completionYear = e.target.value;
        updateActiveFilterCount();
        renderCards();
    });

    // Luxury
    document.getElementById("luxurySelect").addEventListener("change", (e) => {
        filters.luxury = e.target.value;
        updateActiveFilterCount();
        renderCards();
    });

    // Sort
    document.getElementById("sortSelect").addEventListener("change", (e) => {
        filters.sortBy = e.target.value;
        renderCards();
    });

    const minInput = document.getElementById("minPriceRange");
    const maxInput = document.getElementById("maxPriceRange");

    // Initialize price range sliders with dynamic values
    minInput.min = filterRanges.min_price;
    minInput.max = filterRanges.max_price;
    minInput.value = filterRanges.min_price;
    minInput.step = 100000;

    maxInput.min = filterRanges.min_price;
    maxInput.max = filterRanges.max_price;
    maxInput.value = filterRanges.max_price;
    maxInput.step = 100000;

    const updatePriceRange = () => {
        filters.priceRange = [Number(minInput.value), Number(maxInput.value)];
        if (filters.priceRange[1] - filters.priceRange[0] < 100000) {
            maxInput.value = Number(minInput.value) + 100000;
            filters.priceRange[1] = Number(maxInput.value);
        }
        updatePriceLabel();
        updateActiveFilterCount();
        renderCards();
    };

    minInput.addEventListener("input", updatePriceRange);
    maxInput.addEventListener("input", updatePriceRange);
    updatePriceLabel();

    // Initialize square footage range sliders
    const minSqftInput = document.getElementById("minSqftRange");
    const maxSqftInput = document.getElementById("maxSqftRange");

    minSqftInput.min = filterRanges.min_sqft || 0;
    minSqftInput.max = filterRanges.max_sqft || 10000;
    minSqftInput.value = filterRanges.min_sqft || 0;
    minSqftInput.step = 100;

    maxSqftInput.min = filterRanges.min_sqft || 0;
    maxSqftInput.max = filterRanges.max_sqft || 10000;
    maxSqftInput.value = filterRanges.max_sqft || 10000;
    maxSqftInput.step = 100;

    const updateSqftRange = () => {
        filters.sqftRange = [Number(minSqftInput.value), Number(maxSqftInput.value)];
        if (filters.sqftRange[1] - filters.sqftRange[0] < 100) {
            maxSqftInput.value = Number(minSqftInput.value) + 100;
            filters.sqftRange[1] = Number(maxSqftInput.value);
        }
        updateSqftLabel();
        updateActiveFilterCount();
        renderCards();
    };

    minSqftInput.addEventListener("input", updateSqftRange);
    maxSqftInput.addEventListener("input", updateSqftRange);
    updateSqftLabel();

    document.getElementById("resetFilters").addEventListener("click", () => {
        filters.search = '';
        filters.location = 'all';
        filters.neighborhood = 'all';
        filters.waterfrontOnly = false;
        filters.bedrooms = 'all';
        filters.completionQuarter = 'all';
        filters.completionYear = 'all';
        filters.luxury = 'all';
        filters.priceRange = [filterRanges.min_price, filterRanges.max_price];
        filters.sqftRange = [filterRanges.min_sqft || 0, filterRanges.max_sqft || 10000];

        document.getElementById("searchInput").value = '';
        if (locationSelect) locationSelect.value = 'all';
        if (neighborhoodSelect) neighborhoodSelect.value = 'all';
        if (waterfrontCheckbox) waterfrontCheckbox.checked = false;
        document.getElementById("bedroomsSelect").value = 'all';
        document.getElementById("completionQuarterSelect").value = 'all';
        document.getElementById("completionYearSelect").value = 'all';
        document.getElementById("luxurySelect").value = 'all';
        minInput.value = filterRanges.min_price;
        maxInput.value = filterRanges.max_price;
        minSqftInput.value = filterRanges.min_sqft || 0;
        maxSqftInput.value = filterRanges.max_sqft || 10000;
        updatePriceLabel();
        updateSqftLabel();
        updateActiveFilterCount();
        renderCards();
    });

    updateActiveFilterCount();
};

document.getElementById("propertyModal").addEventListener("click", (e) => {
    if (e.target.id === "propertyModal") closeModal();
});
document.getElementById("closeModal").addEventListener("click", closeModal);

document.getElementById("brochureBtn").addEventListener("click", () => {
    if (selectedProperty && selectedProperty.brochure) {
        window.open(selectedProperty.brochure, '_blank');
    } else {
        alert('No brochure available for this property.');
    }
});

document.getElementById("prevImage").addEventListener("click", () => {
    if (!selectedProperty) return;
    carouselIndex = (carouselIndex - 1 + selectedProperty.images.length) % selectedProperty.images.length;
    document.getElementById("carouselImage").src = selectedProperty.images[carouselIndex].image;
    updateCarouselDots(selectedProperty.images);
});

document.getElementById("nextImage").addEventListener("click", () => {
    if (!selectedProperty) return;
    carouselIndex = (carouselIndex + 1) % selectedProperty.images.length;
    document.getElementById("carouselImage").src = selectedProperty.images[carouselIndex].image;
    updateCarouselDots(selectedProperty.images);
});

// Helper functions for WhatsApp
const extractPhoneNumber = (phoneString) => {
    // Remove all non-digit characters
    return phoneString.replace(/\D/g, '');
};

const formatWhatsAppNumber = (phoneNumber) => {
    // If number doesn't start with country code, assume Nigeria (+234)
    if (phoneNumber.startsWith('0')) {
        return '234' + phoneNumber.substring(1);
    } else if (phoneNumber.startsWith('234')) {
        return phoneNumber;
    } else if (phoneNumber.startsWith('+234')) {
        return phoneNumber.substring(1);
    }
    return phoneNumber;
};

document.getElementById("contactBtn").addEventListener("click", () => {
    const panel = document.getElementById('enquiryFormPanel');
    const success = document.getElementById('enquirySuccess');
    if (!panel) return;
    // Reset form when opening fresh (not after a successful submission)
    if (panel.classList.contains('hidden')) {
        const form = document.getElementById('enquiryForm');
        if (form && (success && success.classList.contains('hidden'))) {
            form.reset();
            document.querySelectorAll('.enq-error').forEach(el => el.classList.add('hidden'));
            const genErr = document.getElementById('enqGeneralError');
            if (genErr) genErr.classList.add('hidden');
        }
    }
    panel.classList.toggle('hidden');
});

// Enquiry form submission
document.getElementById('enquiryForm').addEventListener('submit', function(e) {
    e.preventDefault();
    if (!selectedProperty) return;

    // Clear previous errors
    document.querySelectorAll('.enq-error').forEach(el => { el.classList.add('hidden'); el.textContent = ''; });
    const genErr = document.getElementById('enqGeneralError');
    genErr.classList.add('hidden');

    const btn = document.getElementById('enqSubmitBtn');
    btn.disabled = true;
    btn.textContent = 'Sending...';

    const formData = new FormData(this);
    const csrfToken = getCsrfToken();

    fetch(`/crm/enquire/${selectedProperty.id}/`, {
        method: 'POST',
        headers: { 'X-CSRFToken': csrfToken },
        body: formData,
    })
    .then(r => r.json())
    .then(data => {
        if (data.success) {
            if (window.cwTrack) window.cwTrack('enquiry', { property_id: selectedProperty && selectedProperty.id });
            document.getElementById('enquiryForm').classList.add('hidden');
            document.getElementById('enquirySuccess').classList.remove('hidden');
        } else if (data.errors) {
            Object.entries(data.errors).forEach(([field, errs]) => {
                const el = document.querySelector(`.enq-error[data-field="${field}"]`);
                if (el) { el.textContent = Array.isArray(errs) ? errs[0] : errs; el.classList.remove('hidden'); }
            });
            btn.disabled = false;
            btn.textContent = 'Send Enquiry';
        } else {
            genErr.textContent = data.error || 'An error occurred. Please try again.';
            genErr.classList.remove('hidden');
            btn.disabled = false;
            btn.textContent = 'Send Enquiry';
        }
    })
    .catch(() => {
        genErr.textContent = 'Network error. Please try again.';
        genErr.classList.remove('hidden');
        btn.disabled = false;
        btn.textContent = 'Send Enquiry';
    });
});

// Property comparison functions
// This selection set is shared by two features: Compare (side-by-side table,
// capped at MAX_COMPARE since that's what the table/PDF is laid out for) and
// Share (creates a link with no such limit — see createShare/create_shared_list).
const MAX_COMPARE = 5;

const togglePropertySelection = (propertyId) => {
    if (selectedForComparison.has(propertyId)) {
        selectedForComparison.delete(propertyId);
    } else {
        selectedForComparison.add(propertyId);
    }
    updateCompareButton();
    renderCards();
};

const updateCompareButton = () => {
    const wrapper = document.getElementById('compareButton');
    const trigger = document.getElementById('compareTrigger');
    const label = document.getElementById('compareBtnLabel');
    const n = selectedForComparison.size;

    if (n === 0) {
        wrapper.classList.add('hidden');
        updateShareButton();
        return;
    }
    wrapper.classList.remove('hidden');

    if (n === 1) {
        // One picked — guide the user to the second so the feature is discoverable.
        label.textContent = 'Select 1 more to compare';
        trigger.style.background = 'white';
        trigger.style.color = 'var(--ink)';
        trigger.style.border = '1px solid var(--slate-200)';
        trigger.style.boxShadow = 'var(--shadow-lg)';
        trigger.style.cursor = 'default';
    } else if (n > MAX_COMPARE) {
        // Past the compare table's limit — Share still works at this size, Compare doesn't.
        label.textContent = `Deselect to compare (max ${MAX_COMPARE})`;
        trigger.style.background = 'white';
        trigger.style.color = 'var(--slate-500)';
        trigger.style.border = '1px solid var(--slate-200)';
        trigger.style.boxShadow = 'none';
        trigger.style.cursor = 'default';
    } else {
        label.textContent = `Compare (${n})`;
        trigger.style.background = 'var(--coral)';
        trigger.style.color = 'white';
        trigger.style.border = 'none';
        trigger.style.boxShadow = 'var(--shadow-coral)';
        trigger.style.cursor = 'pointer';
    }

    updateShareButton();
};

const updateShareButton = () => {
    if (!window.canShareProperties) return;
    const wrapper = document.getElementById('shareButton');
    const label = document.getElementById('shareBtnLabel');
    if (!wrapper) return;
    const n = selectedForComparison.size;

    if (n === 0) {
        wrapper.classList.add('hidden');
        return;
    }
    wrapper.classList.remove('hidden');
    label.textContent = `Share (${n})`;
};

const openShareModal = () => {
    if (selectedForComparison.size === 0) return;
    document.getElementById('shareSelectedCount').textContent = selectedForComparison.size;
    document.getElementById('shareListName').value = '';
    document.getElementById('shareComments').value = '';
    document.getElementById('shareDuration').value = '72';
    // Always reopen on the form, even if the last visit ended on the success
    // screen (creating a link doesn't close the modal).
    document.getElementById('shareFormView').classList.remove('hidden');
    document.getElementById('shareSuccessView').classList.add('hidden');
    const createBtn = document.getElementById('createShareBtn');
    createBtn.disabled = false;
    createBtn.style.opacity = '1';
    createBtn.innerHTML = '<i class="fas fa-link"></i> Create shareable link';
    const modal = document.getElementById('shareModal');
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    document.body.style.overflow = 'hidden';
};

const closeShareModal = () => {
    const modal = document.getElementById('shareModal');
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    document.body.style.overflow = '';
};

const createShare = async () => {
    const propertyIds = Array.from(selectedForComparison);
    const name = document.getElementById('shareListName').value.trim() || 'Shared Properties';
    const comments = document.getElementById('shareComments').value.trim();
    const duration = document.getElementById('shareDuration').value;
    const btn = document.getElementById('createShareBtn');

    btn.disabled = true;
    btn.style.opacity = '0.7';
    const originalHTML = btn.innerHTML;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Creating link…';

    try {
        const response = await fetch(window.URLS.createSharedList, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': window.CSRF_TOKEN
            },
            body: JSON.stringify({
                name,
                comments,
                property_ids: propertyIds,
                duration_hours: parseInt(duration, 10)
            })
        });
        const result = await response.json();

        if (!response.ok || !result.success) {
            throw new Error(result.error || 'Failed to create share link');
        }

        document.getElementById('shareLinkInput').value = result.share_url;
        document.getElementById('shareFormView').classList.add('hidden');
        document.getElementById('shareSuccessView').classList.remove('hidden');

        selectedForComparison.clear();
        updateCompareButton();
        renderCards();
    } catch (error) {
        console.error('Error creating share link:', error);
        alert(error.message || 'Error creating share link. Please try again.');
    } finally {
        btn.disabled = false;
        btn.style.opacity = '1';
        btn.innerHTML = originalHTML;
    }
};

const showComparison = async () => {
    // Need at least two to compare; the button is in a hint state at one.
    if (selectedForComparison.size < 2) return;
    // Past this, the button is disabled (see updateCompareButton) — Share has no such limit.
    if (selectedForComparison.size > MAX_COMPARE) return;

    const propertyIds = Array.from(selectedForComparison);

    // Get property data for comparison
    const comparisonProperties = properties.filter(p => propertyIds.includes(p.id));

    // Build comparison table
    const comparisonHTML = buildComparisonTable(comparisonProperties);
    document.getElementById('comparisonContent').innerHTML = comparisonHTML;

    // Show modal
    const modal = document.getElementById('comparisonModal');
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    document.body.style.overflow = 'hidden';
};

const buildComparisonTable = (properties) => {
    if (!properties.length) return '<p class="text-slate-600">No properties selected</p>';

    return `
        <div class="overflow-x-auto">
            <table class="w-full border-collapse">
                <thead>
                    <tr class="border-b-2 border-slate-200">
                        <th class="p-3 text-left font-semibold text-slate-900 bg-slate-50 sticky left-0 z-10">Feature</th>
                        ${properties.map(p => `
                            <th class="p-3 text-left font-semibold text-slate-900">
                                <div class="min-w-[200px]">
                                    <img src="${p.thumbnail}" alt="${p.name}" class="w-full h-32 object-cover rounded-lg mb-2" />
                                    <p class="font-semibold text-sm">${p.name}</p>
                                    <p class="text-xs text-slate-500 mt-1">${p.address}</p>
                                </div>
                            </th>
                        `).join('')}
                    </tr>
                </thead>
                <tbody>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Price Range</td>
                        ${properties.map(p => {
                            const prices = p.configurations.map(c => c.price).filter(price => price > 0);
                            const minPrice = prices.length ? Math.min(...prices) : 0;
                            const maxPrice = prices.length ? Math.max(...prices) : 0;
                            return `<td class="p-3">${minPrice === maxPrice ? formatCurrency(minPrice) : `${formatCurrency(minPrice)} - ${formatCurrency(maxPrice)}`}</td>`;
                        }).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Bedrooms</td>
                        ${properties.map(p => {
                            const bedrooms = [...new Set(p.configurations.map(c => c.bedrooms))].sort((a, b) => a - b);
                            return `<td class="p-3">${bedrooms.length === 1 ? bedrooms[0] : `${bedrooms[0]} - ${bedrooms[bedrooms.length - 1]}`}</td>`;
                        }).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Bathrooms</td>
                        ${properties.map(p => {
                            const bathrooms = [...new Set(p.configurations.map(c => c.bathrooms))].sort((a, b) => a - b);
                            return `<td class="p-3">${bathrooms.length === 1 ? bathrooms[0] : `${bathrooms[0]} - ${bathrooms[bathrooms.length - 1]}`}</td>`;
                        }).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Square Metres</td>
                        ${properties.map(p => {
                            const sqft = p.configurations.map(c => c.square_footage);
                            const minSqft = Math.min(...sqft);
                            const maxSqft = Math.max(...sqft);
                            return `<td class="p-3">${minSqft === maxSqft ? formatNumber(minSqft) : `${formatNumber(minSqft)} - ${formatNumber(maxSqft)}`} sqm</td>`;
                        }).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Type</td>
                        ${properties.map(p => `<td class="p-3">${p.luxury_status === 'luxurious' ? '( Luxurious' : 'Standard'}</td>`).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Location</td>
                        ${properties.map(p => `<td class="p-3">${p.location || 'N/A'}</td>`).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Amenities</td>
                        ${properties.map(p => `
                            <td class="p-3">
                                <ul class="text-sm space-y-1">
                                    ${p.amenities.slice(0, 5).map(a => `<li> ${a.name}</li>`).join('')}
                                    ${p.amenities.length > 5 ? `<li class="text-slate-500">+ ${p.amenities.length - 5} more</li>` : ''}
                                </ul>
                            </td>
                        `).join('')}
                    </tr>
                    <tr class="border-b border-slate-100">
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Completion Date</td>
                        ${properties.map(p => `<td class="p-3">${p.completion_date ? new Date(p.completion_date).toLocaleDateString() : 'N/A'}</td>`).join('')}
                    </tr>
                    <tr>
                        <td class="p-3 font-medium text-slate-700 bg-slate-50 sticky left-0">Actions</td>
                        ${properties.map(p => `
                            <td class="p-3">
                                <button onclick="openModalById(${p.id})" class="text-sm text-rose-500 hover:text-rose-600 font-medium">View Details �</button>
                            </td>
                        `).join('')}
                    </tr>
                </tbody>
            </table>
        </div>
    `;
};

const openModalById = (propertyId) => {
    const property = properties.find(p => p.id === propertyId);
    if (property) {
        closeComparisonModal();
        openModal(property);
    }
};

const closeComparisonModal = () => {
    const modal = document.getElementById('comparisonModal');
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    document.body.style.overflow = '';
};

// Event listeners for comparison
document.getElementById('compareButton').addEventListener('click', showComparison);
document.getElementById('closeComparisonModal').addEventListener('click', closeComparisonModal);
document.getElementById('comparisonModal').addEventListener('click', (e) => {
    if (e.target.id === 'comparisonModal') closeComparisonModal();
});

// Event listeners for sharing (agents/employees only — button/modal aren't rendered otherwise)
if (window.canShareProperties) {
    document.getElementById('shareButton').addEventListener('click', openShareModal);
    document.getElementById('closeShareModal').addEventListener('click', closeShareModal);
    document.getElementById('shareModal').addEventListener('click', (e) => {
        if (e.target.id === 'shareModal') closeShareModal();
    });
    document.getElementById('createShareBtn').addEventListener('click', createShare);
    document.getElementById('copyShareLinkBtn').addEventListener('click', () => {
        const input = document.getElementById('shareLinkInput');
        input.select();
        input.setSelectionRange(0, 99999);
        navigator.clipboard.writeText(input.value).catch(() => document.execCommand('copy'));
        const copyBtn = document.getElementById('copyShareLinkBtn');
        copyBtn.innerHTML = '<i class="fas fa-check"></i> Copied!';
        setTimeout(() => { copyBtn.innerHTML = '<i class="fas fa-copy"></i> Copy link'; }, 2000);
    });
}

// Account dropdown toggle now lives in partials/profile_menu.html (shared by all pages).

// ——— Populate hero featured card & stats ———
const populateHero = () => {
    if (!properties.length) return;

    // Stats
    const countEl = document.getElementById('heroStatCount');
    const districtsEl = document.getElementById('heroStatDistricts');
    const highestEl = document.getElementById('heroStatHighest');

    if (countEl) countEl.textContent = properties.length;

    if (districtsEl) {
        const districts = new Set(properties.map(p => p.location || '').filter(Boolean));
        districtsEl.textContent = districts.size;
    }

    if (highestEl) {
        let highest = 0;
        properties.forEach(p => {
            p.configurations.forEach(c => { if (c.price > highest) highest = c.price; });
        });
        if (highest > 0) {
            if (highest >= 1e12) highestEl.textContent = '₦' + (highest / 1e12).toFixed(1) + 'T';
            else if (highest >= 1e9) highestEl.textContent = '₦' + (highest / 1e9).toFixed(1) + 'B';
            else if (highest >= 1e6) highestEl.textContent = '₦' + (highest / 1e6).toFixed(0) + 'M';
            else highestEl.textContent = formatCurrency(highest);
        }
    }

    // Featured card — an admin-pinned property wins if it's in this set
    // (so Favorites only shows the pin when it's actually a favourite);
    // otherwise fall back to a luxury listing, then the newest one.
    // Only consider properties that have at least one configuration — a synced
    // property with none would otherwise crash the reduce() below.
    const featurable = properties.filter(p => p.configurations && p.configurations.length);
    const featured = featurable.find(p => p.is_featured) || featurable.find(p => p.luxury_status === 'luxurious') || featurable[0];
    const card = document.getElementById('heroFeaturedCard');
    if (!card || !featured) return;

    const minConfig = featured.configurations.reduce((min, c) => c.price < min.price ? c : min);

    card.style.background = `url(${featured.thumbnail}) center/cover, var(--slate-200)`;
    card.innerHTML = `
        <div style="position:absolute;inset:0;background:linear-gradient(180deg, rgba(20,24,46,0.10) 0%, rgba(20,24,46,0) 30%, rgba(20,24,46,0.86) 100%);"></div>
        <div style="position:absolute;top:18px;left:18px;right:18px;display:flex;justify-content:space-between;align-items:flex-start;z-index:2;">
            <div style="display:flex;gap:6px;flex-wrap:wrap;">${badgePills(featured)}${(window.isInternalUser && featured.needs_review) ? '<span class="review-flag" title="Needs review"><i class="fas fa-flag"></i></span>' : ''}</div>
            ${favoriteButtonTemplate(featured)}
        </div>
        <div style="position:absolute;left:24px;right:24px;bottom:22px;color:white;z-index:2;">
            <div class="eyebrow" style="color:rgba(255,255,255,0.9);font-size:10.5px;">${featured.address.split(',')[0]}</div>
            <div class="serif-display" style="font-size:44px;margin:4px 0 8px;line-height:1.02;">${featured.name}</div>
            <div style="display:flex;align-items:center;justify-content:space-between;">
                <div style="font-weight:600;font-size:18px;font-variant-numeric:tabular-nums;">${formatCurrency(minConfig.price)}</div>
                <button class="btn-v2" style="background:white;color:var(--ink);padding:9px 16px;border:none;cursor:pointer;">
                    Open · <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>
                </button>
            </div>
        </div>
    `;

    // Click opens modal
    card.addEventListener('click', () => openModal(featured));

    // Favorite button
    const favBtn = card.querySelector('.favorite-toggle');
    if (favBtn) {
        favBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            handleFavoriteToggle(featured.id);
        });
    }
};

// The hero is decorative — a failure here must never stop the grid from rendering.
try {
    populateHero();
} catch (error) {
    console.error('Hero initialization error:', error);
}

try {
    initFilters();
    if (filtersVisible) {
        toggleFilterBar();
    }
    renderCards();
} catch (error) {
    console.error('Initialization error:', error);
    document.getElementById("locationSections").innerHTML = `
        <div style="border-radius: var(--r-lg); border: 1px solid var(--coral-100); background: var(--coral-50); padding: 40px; text-align: center; color: var(--coral-700);">
            <p style="font-weight:600;margin-bottom:8px;">Error loading properties</p>
            <p style="font-size:14px;">${error.message}</p>
            <p style="font-size:12px;margin-top:8px;color:var(--slate-500);">Check console for details</p>
        </div>`;
}
