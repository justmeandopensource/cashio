--
-- PostgreSQL database dump
--

-- Dumped from database version 18.4
-- Dumped by pg_dump version 18.4

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: account_subtype; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.account_subtype AS ENUM (
    'current_account',
    'savings_account',
    'isa',
    'fixed_deposit',
    'recurring_deposit',
    'pension',
    'gift_card',
    'cash',
    'fixed_asset',
    'depreciating_asset',
    'insurance',
    'savings_scheme',
    'credit_card',
    'loan',
    'other'
);


--
-- Name: account_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.account_type AS ENUM (
    'asset',
    'liability'
);


--
-- Name: asset_transaction_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.asset_transaction_type AS ENUM (
    'buy',
    'sell'
);


--
-- Name: budget_period; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.budget_period AS ENUM (
    'monthly',
    'yearly'
);


--
-- Name: category_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.category_type AS ENUM (
    'income',
    'expense'
);


--
-- Name: mf_transaction_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.mf_transaction_type AS ENUM (
    'buy',
    'sell',
    'switch_out',
    'switch_in'
);


--
-- Name: nav_service_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.nav_service_type AS ENUM (
    'india',
    'uk'
);


--
-- Name: transfer_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.transfer_type AS ENUM (
    'source',
    'destination'
);


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: accounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.accounts (
    account_id integer NOT NULL,
    ledger_id integer NOT NULL,
    name character varying(100) NOT NULL,
    description character varying(100),
    type public.account_type NOT NULL,
    opening_balance numeric(15,2) NOT NULL,
    balance numeric(15,2) NOT NULL,
    net_balance numeric(15,2) NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    subtype public.account_subtype DEFAULT 'other'::public.account_subtype NOT NULL,
    owner character varying(100)
);


--
-- Name: accounts_account_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.accounts_account_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: accounts_account_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.accounts_account_id_seq OWNED BY public.accounts.account_id;


--
-- Name: amcs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.amcs (
    amc_id integer NOT NULL,
    ledger_id integer NOT NULL,
    name character varying(100) NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP
);


--
-- Name: COLUMN amcs.updated_at; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.amcs.updated_at IS 'Timestamp when the AMC was last updated';


--
-- Name: amcs_amc_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.amcs_amc_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: amcs_amc_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.amcs_amc_id_seq OWNED BY public.amcs.amc_id;


--
-- Name: api_tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.api_tokens (
    id integer NOT NULL,
    user_id integer NOT NULL,
    token_hash character varying(64) NOT NULL,
    name character varying(100) NOT NULL,
    last4 character varying(4) NOT NULL,
    revoked boolean NOT NULL,
    last_used_at timestamp without time zone,
    expires_at timestamp without time zone,
    created_at timestamp without time zone NOT NULL
);


--
-- Name: api_tokens_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.api_tokens_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: api_tokens_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.api_tokens_id_seq OWNED BY public.api_tokens.id;


--
-- Name: asset_transactions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.asset_transactions (
    asset_transaction_id integer NOT NULL,
    ledger_id integer NOT NULL,
    physical_asset_id integer NOT NULL,
    transaction_type public.asset_transaction_type NOT NULL,
    quantity numeric(15,6) NOT NULL,
    price_per_unit numeric(15,2) NOT NULL,
    total_amount numeric(15,2) NOT NULL,
    account_id integer NOT NULL,
    financial_transaction_id integer NOT NULL,
    transaction_date timestamp without time zone NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone
);


--
-- Name: asset_transactions_asset_transaction_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.asset_transactions_asset_transaction_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: asset_transactions_asset_transaction_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.asset_transactions_asset_transaction_id_seq OWNED BY public.asset_transactions.asset_transaction_id;


--
-- Name: asset_types; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.asset_types (
    asset_type_id integer NOT NULL,
    ledger_id integer NOT NULL,
    name character varying(100) NOT NULL,
    unit_name character varying(50) NOT NULL,
    unit_symbol character varying(10) NOT NULL,
    description character varying(500),
    created_at timestamp without time zone
);


--
-- Name: asset_types_asset_type_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.asset_types_asset_type_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: asset_types_asset_type_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.asset_types_asset_type_id_seq OWNED BY public.asset_types.asset_type_id;


--
-- Name: budgets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.budgets (
    budget_id integer NOT NULL,
    user_id integer NOT NULL,
    ledger_id integer NOT NULL,
    category_id integer NOT NULL,
    period public.budget_period NOT NULL,
    amount numeric(15,2) NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT budgets_amount_check CHECK ((amount > (0)::numeric))
);


--
-- Name: budgets_budget_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.budgets_budget_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: budgets_budget_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.budgets_budget_id_seq OWNED BY public.budgets.budget_id;


--
-- Name: categories; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.categories (
    category_id integer NOT NULL,
    user_id integer NOT NULL,
    parent_category_id integer,
    name character varying(100) NOT NULL,
    type public.category_type NOT NULL,
    is_group boolean NOT NULL
);


--
-- Name: categories_category_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.categories_category_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: categories_category_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.categories_category_id_seq OWNED BY public.categories.category_id;


--
-- Name: ledgers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ledgers (
    ledger_id integer NOT NULL,
    user_id integer NOT NULL,
    name character varying(100) NOT NULL,
    description character varying(100),
    currency_symbol character varying(10) NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    nav_service_type character varying(10) DEFAULT 'india'::character varying NOT NULL,
    CONSTRAINT ledgers_nav_service_type_check CHECK (((nav_service_type)::text = ANY (ARRAY[('india'::character varying)::text, ('uk'::character varying)::text])))
);


--
-- Name: ledgers_ledger_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ledgers_ledger_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: ledgers_ledger_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ledgers_ledger_id_seq OWNED BY public.ledgers.ledger_id;


--
-- Name: mf_transactions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mf_transactions (
    mf_transaction_id integer NOT NULL,
    ledger_id integer NOT NULL,
    mutual_fund_id integer NOT NULL,
    transaction_type public.mf_transaction_type NOT NULL,
    units numeric(15,3) NOT NULL,
    nav_per_unit numeric(15,4) NOT NULL,
    total_amount numeric(15,2) NOT NULL,
    account_id integer,
    target_fund_id integer,
    financial_transaction_id integer,
    transaction_date timestamp without time zone NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    linked_transaction_id integer,
    realized_gain numeric(15,2),
    cost_basis_of_units_sold numeric(15,2),
    amount_excluding_charges numeric(15,2) NOT NULL,
    other_charges numeric(15,2) DEFAULT 0 NOT NULL,
    linked_charge_transaction_id integer
);


--
-- Name: mf_transactions_mf_transaction_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mf_transactions_mf_transaction_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mf_transactions_mf_transaction_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mf_transactions_mf_transaction_id_seq OWNED BY public.mf_transactions.mf_transaction_id;


--
-- Name: mutual_funds; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mutual_funds (
    mutual_fund_id integer NOT NULL,
    ledger_id integer NOT NULL,
    amc_id integer NOT NULL,
    name character varying(100) NOT NULL,
    total_units numeric(15,3) NOT NULL,
    average_cost_per_unit numeric(15,4) NOT NULL,
    latest_nav numeric(15,4) NOT NULL,
    last_nav_update timestamp without time zone,
    current_value numeric(15,2) NOT NULL,
    total_realized_gain numeric(15,4) NOT NULL,
    total_invested_cash numeric(15,4) NOT NULL,
    external_cash_invested numeric(15,4) NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    plan character varying(50),
    code character varying(50),
    owner character varying(100),
    asset_class character varying(50),
    asset_sub_class character varying(50)
);


--
-- Name: COLUMN mutual_funds.plan; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.mutual_funds.plan IS 'Plan type (e.g., Direct Growth, Regular Reinvestment)';


--
-- Name: COLUMN mutual_funds.code; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.mutual_funds.code IS 'Unique code for the mutual fund';


--
-- Name: COLUMN mutual_funds.owner; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.mutual_funds.owner IS 'Owner name (optional) - allows same fund names for different owners';


--
-- Name: COLUMN mutual_funds.asset_class; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.mutual_funds.asset_class IS 'Asset class (Equity, Debt, Hybrid, Others)';


--
-- Name: COLUMN mutual_funds.asset_sub_class; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.mutual_funds.asset_sub_class IS 'Asset sub-class (e.g., large cap, mid cap for equity)';


--
-- Name: mutual_funds_mutual_fund_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mutual_funds_mutual_fund_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mutual_funds_mutual_fund_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mutual_funds_mutual_fund_id_seq OWNED BY public.mutual_funds.mutual_fund_id;


--
-- Name: physical_assets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.physical_assets (
    physical_asset_id integer NOT NULL,
    ledger_id integer NOT NULL,
    asset_type_id integer NOT NULL,
    name character varying(100) NOT NULL,
    total_quantity numeric(15,6) NOT NULL,
    average_cost_per_unit numeric(15,2) NOT NULL,
    latest_price_per_unit numeric(15,2) NOT NULL,
    last_price_update timestamp without time zone,
    current_value numeric(15,2) NOT NULL,
    notes character varying(500),
    created_at timestamp without time zone,
    updated_at timestamp without time zone
);


--
-- Name: physical_assets_physical_asset_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.physical_assets_physical_asset_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: physical_assets_physical_asset_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.physical_assets_physical_asset_id_seq OWNED BY public.physical_assets.physical_asset_id;


--
-- Name: refresh_tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.refresh_tokens (
    id integer NOT NULL,
    user_id integer NOT NULL,
    token_hash character varying(64) NOT NULL,
    expires_at timestamp without time zone NOT NULL,
    created_at timestamp without time zone NOT NULL
);


--
-- Name: refresh_tokens_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.refresh_tokens_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: refresh_tokens_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.refresh_tokens_id_seq OWNED BY public.refresh_tokens.id;


--
-- Name: tags; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tags (
    tag_id integer NOT NULL,
    user_id integer NOT NULL,
    name character varying(50) NOT NULL
);


--
-- Name: tags_tag_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tags_tag_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tags_tag_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tags_tag_id_seq OWNED BY public.tags.tag_id;


--
-- Name: transaction_splits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.transaction_splits (
    split_id integer NOT NULL,
    transaction_id integer NOT NULL,
    category_id integer,
    credit numeric(15,2) NOT NULL,
    debit numeric(15,2) NOT NULL,
    notes character varying(500)
);


--
-- Name: COLUMN transaction_splits.category_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.transaction_splits.category_id IS 'Category for this split; NULL for the transfer portion of a transfer-with-fee';


--
-- Name: transaction_splits_split_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.transaction_splits_split_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: transaction_splits_split_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.transaction_splits_split_id_seq OWNED BY public.transaction_splits.split_id;


--
-- Name: transaction_tags; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.transaction_tags (
    id integer NOT NULL,
    transaction_id integer NOT NULL,
    tag_id integer NOT NULL
);


--
-- Name: transaction_tags_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.transaction_tags_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: transaction_tags_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.transaction_tags_id_seq OWNED BY public.transaction_tags.id;


--
-- Name: transactions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.transactions (
    transaction_id integer NOT NULL,
    account_id integer NOT NULL,
    category_id integer,
    credit numeric(15,2) NOT NULL,
    debit numeric(15,2) NOT NULL,
    date timestamp without time zone NOT NULL,
    notes character varying(500),
    is_split boolean NOT NULL,
    is_transfer boolean NOT NULL,
    transfer_id uuid,
    transfer_type public.transfer_type,
    created_at timestamp without time zone,
    is_asset_transaction boolean DEFAULT false NOT NULL,
    is_mf_transaction boolean DEFAULT false NOT NULL,
    store character varying(200),
    location character varying(200)
);


--
-- Name: COLUMN transactions.store; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.transactions.store IS 'Optional store name where the transaction occurred';


--
-- Name: COLUMN transactions.location; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.transactions.location IS 'Optional location where the transaction occurred';


--
-- Name: transactions_transaction_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.transactions_transaction_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: transactions_transaction_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.transactions_transaction_id_seq OWNED BY public.transactions.transaction_id;


--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    user_id integer NOT NULL,
    full_name character varying(100) NOT NULL,
    username character varying(50) NOT NULL,
    email character varying(100) NOT NULL,
    hashed_password character varying(100) NOT NULL,
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    default_ledger_id integer
);


--
-- Name: users_user_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.users_user_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: users_user_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.users_user_id_seq OWNED BY public.users.user_id;


--
-- Name: accounts account_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts ALTER COLUMN account_id SET DEFAULT nextval('public.accounts_account_id_seq'::regclass);


--
-- Name: amcs amc_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.amcs ALTER COLUMN amc_id SET DEFAULT nextval('public.amcs_amc_id_seq'::regclass);


--
-- Name: api_tokens id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens ALTER COLUMN id SET DEFAULT nextval('public.api_tokens_id_seq'::regclass);


--
-- Name: asset_transactions asset_transaction_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions ALTER COLUMN asset_transaction_id SET DEFAULT nextval('public.asset_transactions_asset_transaction_id_seq'::regclass);


--
-- Name: asset_types asset_type_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_types ALTER COLUMN asset_type_id SET DEFAULT nextval('public.asset_types_asset_type_id_seq'::regclass);


--
-- Name: budgets budget_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets ALTER COLUMN budget_id SET DEFAULT nextval('public.budgets_budget_id_seq'::regclass);


--
-- Name: categories category_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories ALTER COLUMN category_id SET DEFAULT nextval('public.categories_category_id_seq'::regclass);


--
-- Name: ledgers ledger_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledgers ALTER COLUMN ledger_id SET DEFAULT nextval('public.ledgers_ledger_id_seq'::regclass);


--
-- Name: mf_transactions mf_transaction_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions ALTER COLUMN mf_transaction_id SET DEFAULT nextval('public.mf_transactions_mf_transaction_id_seq'::regclass);


--
-- Name: mutual_funds mutual_fund_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mutual_funds ALTER COLUMN mutual_fund_id SET DEFAULT nextval('public.mutual_funds_mutual_fund_id_seq'::regclass);


--
-- Name: physical_assets physical_asset_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.physical_assets ALTER COLUMN physical_asset_id SET DEFAULT nextval('public.physical_assets_physical_asset_id_seq'::regclass);


--
-- Name: refresh_tokens id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.refresh_tokens ALTER COLUMN id SET DEFAULT nextval('public.refresh_tokens_id_seq'::regclass);


--
-- Name: tags tag_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tags ALTER COLUMN tag_id SET DEFAULT nextval('public.tags_tag_id_seq'::regclass);


--
-- Name: transaction_splits split_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_splits ALTER COLUMN split_id SET DEFAULT nextval('public.transaction_splits_split_id_seq'::regclass);


--
-- Name: transaction_tags id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_tags ALTER COLUMN id SET DEFAULT nextval('public.transaction_tags_id_seq'::regclass);


--
-- Name: transactions transaction_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transactions ALTER COLUMN transaction_id SET DEFAULT nextval('public.transactions_transaction_id_seq'::regclass);


--
-- Name: users user_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users ALTER COLUMN user_id SET DEFAULT nextval('public.users_user_id_seq'::regclass);


--
-- Name: accounts accounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT accounts_pkey PRIMARY KEY (account_id);


--
-- Name: amcs amcs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.amcs
    ADD CONSTRAINT amcs_pkey PRIMARY KEY (amc_id);


--
-- Name: api_tokens api_tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_pkey PRIMARY KEY (id);


--
-- Name: api_tokens api_tokens_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_token_hash_key UNIQUE (token_hash);


--
-- Name: asset_transactions asset_transactions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions
    ADD CONSTRAINT asset_transactions_pkey PRIMARY KEY (asset_transaction_id);


--
-- Name: asset_types asset_types_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_types
    ADD CONSTRAINT asset_types_pkey PRIMARY KEY (asset_type_id);


--
-- Name: budgets budgets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets
    ADD CONSTRAINT budgets_pkey PRIMARY KEY (budget_id);


--
-- Name: categories categories_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_pkey PRIMARY KEY (category_id);


--
-- Name: ledgers ledgers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledgers
    ADD CONSTRAINT ledgers_pkey PRIMARY KEY (ledger_id);


--
-- Name: mf_transactions mf_transactions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_pkey PRIMARY KEY (mf_transaction_id);


--
-- Name: mutual_funds mutual_funds_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mutual_funds
    ADD CONSTRAINT mutual_funds_pkey PRIMARY KEY (mutual_fund_id);


--
-- Name: physical_assets physical_assets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.physical_assets
    ADD CONSTRAINT physical_assets_pkey PRIMARY KEY (physical_asset_id);


--
-- Name: refresh_tokens refresh_tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.refresh_tokens
    ADD CONSTRAINT refresh_tokens_pkey PRIMARY KEY (id);


--
-- Name: refresh_tokens refresh_tokens_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.refresh_tokens
    ADD CONSTRAINT refresh_tokens_token_hash_key UNIQUE (token_hash);


--
-- Name: tags tags_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tags
    ADD CONSTRAINT tags_pkey PRIMARY KEY (tag_id);


--
-- Name: transaction_splits transaction_splits_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_splits
    ADD CONSTRAINT transaction_splits_pkey PRIMARY KEY (split_id);


--
-- Name: transaction_tags transaction_tags_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_tags
    ADD CONSTRAINT transaction_tags_pkey PRIMARY KEY (id);


--
-- Name: transactions transactions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transactions
    ADD CONSTRAINT transactions_pkey PRIMARY KEY (transaction_id);


--
-- Name: budgets uq_budget_user_ledger_category_period; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets
    ADD CONSTRAINT uq_budget_user_ledger_category_period UNIQUE (user_id, ledger_id, category_id, period);


--
-- Name: accounts uq_ledger_account_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT uq_ledger_account_name UNIQUE (ledger_id, name);


--
-- Name: amcs uq_ledger_amc_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.amcs
    ADD CONSTRAINT uq_ledger_amc_name UNIQUE (ledger_id, name);


--
-- Name: asset_types uq_ledger_asset_type_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_types
    ADD CONSTRAINT uq_ledger_asset_type_name UNIQUE (ledger_id, name);


--
-- Name: physical_assets uq_ledger_physical_asset_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.physical_assets
    ADD CONSTRAINT uq_ledger_physical_asset_name UNIQUE (ledger_id, name);


--
-- Name: categories uq_parent_category_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT uq_parent_category_name UNIQUE (parent_category_id, name);


--
-- Name: transaction_tags uq_transaction_tag; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_tags
    ADD CONSTRAINT uq_transaction_tag UNIQUE (transaction_id, tag_id);


--
-- Name: ledgers uq_user_ledger_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledgers
    ADD CONSTRAINT uq_user_ledger_name UNIQUE (user_id, name);


--
-- Name: tags uq_user_tag_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tags
    ADD CONSTRAINT uq_user_tag_name UNIQUE (user_id, name);


--
-- Name: users users_email_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_email_key UNIQUE (email);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (user_id);


--
-- Name: users users_username_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_username_key UNIQUE (username);


--
-- Name: idx_accounts_ledger_subtype; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_accounts_ledger_subtype ON public.accounts USING btree (ledger_id, subtype);


--
-- Name: idx_amcs_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_amcs_ledger_id ON public.amcs USING btree (ledger_id);


--
-- Name: idx_api_tokens_token_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_api_tokens_token_hash ON public.api_tokens USING btree (token_hash);


--
-- Name: idx_api_tokens_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_api_tokens_user_id ON public.api_tokens USING btree (user_id);


--
-- Name: idx_asset_transactions_account_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_asset_transactions_account_id ON public.asset_transactions USING btree (account_id);


--
-- Name: idx_asset_transactions_asset_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_asset_transactions_asset_id ON public.asset_transactions USING btree (physical_asset_id);


--
-- Name: idx_asset_transactions_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_asset_transactions_date ON public.asset_transactions USING btree (transaction_date);


--
-- Name: idx_asset_transactions_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_asset_transactions_ledger_id ON public.asset_transactions USING btree (ledger_id);


--
-- Name: idx_asset_types_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_asset_types_ledger_id ON public.asset_types USING btree (ledger_id);


--
-- Name: idx_budgets_category_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_budgets_category_id ON public.budgets USING btree (category_id);


--
-- Name: idx_budgets_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_budgets_ledger_id ON public.budgets USING btree (ledger_id);


--
-- Name: idx_budgets_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_budgets_user_id ON public.budgets USING btree (user_id);


--
-- Name: idx_mf_transactions_account_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_account_id ON public.mf_transactions USING btree (account_id);


--
-- Name: idx_mf_transactions_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_date ON public.mf_transactions USING btree (transaction_date);


--
-- Name: idx_mf_transactions_financial_transaction_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_financial_transaction_id ON public.mf_transactions USING btree (financial_transaction_id);


--
-- Name: idx_mf_transactions_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_ledger_id ON public.mf_transactions USING btree (ledger_id);


--
-- Name: idx_mf_transactions_linked_charge_transaction_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_linked_charge_transaction_id ON public.mf_transactions USING btree (linked_charge_transaction_id);


--
-- Name: idx_mf_transactions_linked_transaction_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_linked_transaction_id ON public.mf_transactions USING btree (linked_transaction_id);


--
-- Name: idx_mf_transactions_mutual_fund_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_mutual_fund_id ON public.mf_transactions USING btree (mutual_fund_id);


--
-- Name: idx_mf_transactions_target_fund_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mf_transactions_target_fund_id ON public.mf_transactions USING btree (target_fund_id);


--
-- Name: idx_mutual_funds_amc_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mutual_funds_amc_id ON public.mutual_funds USING btree (amc_id);


--
-- Name: idx_mutual_funds_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mutual_funds_ledger_id ON public.mutual_funds USING btree (ledger_id);


--
-- Name: idx_mutual_funds_ledger_name_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_mutual_funds_ledger_name_owner ON public.mutual_funds USING btree (ledger_id, name, COALESCE(owner, ''::character varying));


--
-- Name: idx_physical_assets_asset_type_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_physical_assets_asset_type_id ON public.physical_assets USING btree (asset_type_id);


--
-- Name: idx_physical_assets_ledger_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_physical_assets_ledger_id ON public.physical_assets USING btree (ledger_id);


--
-- Name: idx_refresh_tokens_token_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_refresh_tokens_token_hash ON public.refresh_tokens USING btree (token_hash);


--
-- Name: idx_refresh_tokens_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_refresh_tokens_user_id ON public.refresh_tokens USING btree (user_id);


--
-- Name: idx_transaction_tags_tag_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transaction_tags_tag_id ON public.transaction_tags USING btree (tag_id);


--
-- Name: idx_transaction_tags_transaction_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transaction_tags_transaction_id ON public.transaction_tags USING btree (transaction_id);


--
-- Name: idx_transaction_tags_transaction_id_tag_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transaction_tags_transaction_id_tag_id ON public.transaction_tags USING btree (transaction_id, tag_id);


--
-- Name: idx_transactions_account_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_account_id ON public.transactions USING btree (account_id);


--
-- Name: idx_transactions_account_id_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_account_id_date ON public.transactions USING btree (account_id, date);


--
-- Name: idx_transactions_category_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_category_id ON public.transactions USING btree (category_id);


--
-- Name: idx_transactions_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_date ON public.transactions USING btree (date);


--
-- Name: idx_transactions_is_asset_transaction; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_is_asset_transaction ON public.transactions USING btree (is_asset_transaction);


--
-- Name: idx_transactions_is_mf_transaction; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_transactions_is_mf_transaction ON public.transactions USING btree (is_mf_transaction);


--
-- Name: accounts accounts_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT accounts_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: amcs amcs_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.amcs
    ADD CONSTRAINT amcs_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: api_tokens api_tokens_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_tokens
    ADD CONSTRAINT api_tokens_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;


--
-- Name: asset_transactions asset_transactions_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions
    ADD CONSTRAINT asset_transactions_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(account_id);


--
-- Name: asset_transactions asset_transactions_financial_transaction_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions
    ADD CONSTRAINT asset_transactions_financial_transaction_id_fkey FOREIGN KEY (financial_transaction_id) REFERENCES public.transactions(transaction_id);


--
-- Name: asset_transactions asset_transactions_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions
    ADD CONSTRAINT asset_transactions_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: asset_transactions asset_transactions_physical_asset_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_transactions
    ADD CONSTRAINT asset_transactions_physical_asset_id_fkey FOREIGN KEY (physical_asset_id) REFERENCES public.physical_assets(physical_asset_id);


--
-- Name: asset_types asset_types_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.asset_types
    ADD CONSTRAINT asset_types_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: budgets budgets_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets
    ADD CONSTRAINT budgets_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(category_id) ON DELETE CASCADE;


--
-- Name: budgets budgets_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets
    ADD CONSTRAINT budgets_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id) ON DELETE CASCADE;


--
-- Name: budgets budgets_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.budgets
    ADD CONSTRAINT budgets_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;


--
-- Name: categories categories_parent_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_parent_category_id_fkey FOREIGN KEY (parent_category_id) REFERENCES public.categories(category_id);


--
-- Name: categories categories_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.categories
    ADD CONSTRAINT categories_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id);


--
-- Name: ledgers ledgers_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledgers
    ADD CONSTRAINT ledgers_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id);


--
-- Name: mf_transactions mf_transactions_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(account_id);


--
-- Name: mf_transactions mf_transactions_financial_transaction_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_financial_transaction_id_fkey FOREIGN KEY (financial_transaction_id) REFERENCES public.transactions(transaction_id);


--
-- Name: mf_transactions mf_transactions_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: mf_transactions mf_transactions_linked_charge_transaction_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_linked_charge_transaction_id_fkey FOREIGN KEY (linked_charge_transaction_id) REFERENCES public.transactions(transaction_id);


--
-- Name: mf_transactions mf_transactions_mutual_fund_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_mutual_fund_id_fkey FOREIGN KEY (mutual_fund_id) REFERENCES public.mutual_funds(mutual_fund_id);


--
-- Name: mf_transactions mf_transactions_target_fund_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mf_transactions
    ADD CONSTRAINT mf_transactions_target_fund_id_fkey FOREIGN KEY (target_fund_id) REFERENCES public.mutual_funds(mutual_fund_id);


--
-- Name: mutual_funds mutual_funds_amc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mutual_funds
    ADD CONSTRAINT mutual_funds_amc_id_fkey FOREIGN KEY (amc_id) REFERENCES public.amcs(amc_id);


--
-- Name: mutual_funds mutual_funds_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mutual_funds
    ADD CONSTRAINT mutual_funds_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: physical_assets physical_assets_asset_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.physical_assets
    ADD CONSTRAINT physical_assets_asset_type_id_fkey FOREIGN KEY (asset_type_id) REFERENCES public.asset_types(asset_type_id);


--
-- Name: physical_assets physical_assets_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.physical_assets
    ADD CONSTRAINT physical_assets_ledger_id_fkey FOREIGN KEY (ledger_id) REFERENCES public.ledgers(ledger_id);


--
-- Name: refresh_tokens refresh_tokens_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.refresh_tokens
    ADD CONSTRAINT refresh_tokens_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;


--
-- Name: tags tags_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tags
    ADD CONSTRAINT tags_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id);


--
-- Name: transaction_splits transaction_splits_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_splits
    ADD CONSTRAINT transaction_splits_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(category_id);


--
-- Name: transaction_splits transaction_splits_transaction_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_splits
    ADD CONSTRAINT transaction_splits_transaction_id_fkey FOREIGN KEY (transaction_id) REFERENCES public.transactions(transaction_id);


--
-- Name: transaction_tags transaction_tags_tag_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_tags
    ADD CONSTRAINT transaction_tags_tag_id_fkey FOREIGN KEY (tag_id) REFERENCES public.tags(tag_id) ON DELETE CASCADE;


--
-- Name: transaction_tags transaction_tags_transaction_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transaction_tags
    ADD CONSTRAINT transaction_tags_transaction_id_fkey FOREIGN KEY (transaction_id) REFERENCES public.transactions(transaction_id) ON DELETE CASCADE;


--
-- Name: transactions transactions_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transactions
    ADD CONSTRAINT transactions_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(account_id);


--
-- Name: transactions transactions_category_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.transactions
    ADD CONSTRAINT transactions_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.categories(category_id);


--
-- Name: users users_default_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_default_ledger_id_fkey FOREIGN KEY (default_ledger_id) REFERENCES public.ledgers(ledger_id) ON DELETE SET NULL;


--
-- PostgreSQL database dump complete
--
